import json
from pathlib import Path

import anyio
import msgspec
import pytest

from untether.model import ActionEvent, CompletedEvent, ResumeToken, StartedEvent
from untether.runners.opencode import (
    ENGINE,
    OpenCodeRunner,
    OpenCodeStreamState,
    _read_opencode_default_model,
    build_runner,
    translate_opencode_event,
)
from untether.schemas import opencode as opencode_schema


def _load_fixture(name: str) -> list[opencode_schema.OpenCodeEvent]:
    path = Path(__file__).parent / "fixtures" / name
    events: list[opencode_schema.OpenCodeEvent] = []
    for line in path.read_bytes().splitlines():
        if not line.strip():
            continue
        try:
            events.append(opencode_schema.decode_event(line))
        except Exception as exc:
            raise AssertionError(
                f"{name} contained unparseable line: {line!r}"
            ) from exc
    return events


def _decode_event(payload: dict) -> opencode_schema.OpenCodeEvent:
    return opencode_schema.decode_event(json.dumps(payload).encode("utf-8"))


def test_opencode_resume_format_and_extract() -> None:
    runner = OpenCodeRunner(opencode_cmd="opencode")
    token = ResumeToken(engine=ENGINE, value="ses_abc123")

    assert runner.format_resume(token) == "`opencode --session ses_abc123`"
    assert runner.extract_resume("`opencode --session ses_abc123`") == token
    assert runner.extract_resume("opencode run -s ses_other") == ResumeToken(
        engine=ENGINE, value="ses_other"
    )
    assert runner.extract_resume("opencode -s ses_other") == ResumeToken(
        engine=ENGINE, value="ses_other"
    )
    assert runner.extract_resume("`claude --resume sid`") is None
    assert runner.extract_resume("`codex resume sid`") is None


def test_translate_success_fixture() -> None:
    state = OpenCodeStreamState()
    events: list = []
    for event in _load_fixture("opencode_stream_success.jsonl"):
        events.extend(translate_opencode_event(event, title="opencode", state=state))

    assert isinstance(events[0], StartedEvent)
    started = next(evt for evt in events if isinstance(evt, StartedEvent))
    assert started.resume.value == "ses_494719016ffe85dkDMj0FPRbHK"
    assert started.resume.engine == ENGINE

    action_events = [evt for evt in events if isinstance(evt, ActionEvent)]
    assert len(action_events) == 1

    completed_actions = [evt for evt in action_events if evt.phase == "completed"]
    assert len(completed_actions) == 1
    assert completed_actions[0].action.kind == "command"
    assert completed_actions[0].ok is True

    completed = next(evt for evt in events if isinstance(evt, CompletedEvent))
    assert events[-1] == completed
    assert completed.ok is True
    assert completed.resume == started.resume
    assert completed.answer == "```\nhello\n```"


def test_opencode_two_runs_through_real_translation() -> None:
    """#417: the real nested OpenCode usage shape accumulates as ``per_run``
    in the session ledger (two runs of the success fixture)."""
    from untether import runner_bridge as rb
    from untether.session_costs import get_session_cost_ledger

    sid = "ses_417_two_runs"
    for i in range(2):
        state = OpenCodeStreamState()
        events: list = []
        for event in _load_fixture("opencode_stream_success.jsonl"):
            events.extend(
                translate_opencode_event(event, title="opencode", state=state)
            )
        completed = next(evt for evt in events if isinstance(evt, CompletedEvent))
        usage = completed.usage
        assert usage is not None
        out = rb._apply_token_delta("opencode", sid, usage, resumed=i > 0)
        assert out is not None
        assert out["usage"] == usage["usage"]
        assert "session_total_usage" in out
    tokens = get_session_cost_ledger().session_tokens("opencode", sid)
    assert tokens is not None
    assert tokens.totals["input_tokens"] == 44886
    assert tokens.totals["cache_read_tokens"] == 42830
    assert tokens.totals["output_tokens"] == 236
    assert tokens.runs == 2


def test_translate_missing_reason_success() -> None:
    state = OpenCodeStreamState()
    events: list = []
    for event in _load_fixture("opencode_stream_success_no_reason.jsonl"):
        events.extend(translate_opencode_event(event, title="opencode", state=state))

    started = next(evt for evt in events if isinstance(evt, StartedEvent))
    runner = OpenCodeRunner(opencode_cmd="opencode")
    fallback = runner.stream_end_events(
        resume=None,
        found_session=started.resume,
        state=state,
    )

    completed = next(evt for evt in fallback if isinstance(evt, CompletedEvent))
    assert completed.ok is True
    assert completed.resume == started.resume
    assert completed.answer == "All done."


def test_translate_accumulates_text() -> None:
    state = OpenCodeStreamState()

    events = translate_opencode_event(
        _decode_event({"type": "step_start", "sessionID": "ses_test123", "part": {}}),
        title="opencode",
        state=state,
    )
    assert len(events) == 1
    assert isinstance(events[0], StartedEvent)

    translate_opencode_event(
        _decode_event(
            {
                "type": "text",
                "sessionID": "ses_test123",
                "part": {"id": "prt_1", "type": "text", "text": "Hello"},
            }
        ),
        title="opencode",
        state=state,
    )
    translate_opencode_event(
        _decode_event(
            {
                "type": "text",
                "sessionID": "ses_test123",
                "part": {"id": "prt_2", "type": "text", "text": "World"},
            }
        ),
        title="opencode",
        state=state,
    )

    # #955: distinct text parts are separated, never glued together.
    assert state.last_text == "Hello\n\nWorld"

    events = translate_opencode_event(
        _decode_event(
            {
                "type": "step_finish",
                "sessionID": "ses_test123",
                "part": {
                    "reason": "stop",
                    "tokens": {"input": 100, "output": 10},
                    "cost": 0.005,
                },
            }
        ),
        title="opencode",
        state=state,
    )

    assert len(events) == 1
    completed = events[0]
    assert isinstance(completed, CompletedEvent)
    assert completed.answer == "Hello\n\nWorld"
    assert completed.ok is True
    assert completed.usage is not None
    assert completed.usage["total_cost_usd"] == 0.005
    assert completed.usage["usage"]["input_tokens"] == 100
    assert completed.usage["usage"]["output_tokens"] == 10


def _text_event(text: str, part_id: str | None) -> opencode_schema.OpenCodeEvent:
    part: dict = {"type": "text", "text": text}
    if part_id is not None:
        part["id"] = part_id
    return _decode_event({"type": "text", "sessionID": "ses_t955", "part": part})


def test_translate_text_parts_across_tool_call_keep_separator() -> None:
    """#955: text, a tool call, then more text must not run together."""
    state = OpenCodeStreamState(session_id="ses_t955", emitted_started=True)
    translate_opencode_event(
        _text_event("I'll read CLAUDE.md.", "prt_a"), title="opencode", state=state
    )
    translate_opencode_event(
        _decode_event(
            {
                "type": "tool_use",
                "sessionID": "ses_t955",
                "part": {
                    "id": "prt_tool",
                    "callID": "call_1",
                    "tool": "read",
                    "state": {
                        "status": "completed",
                        "input": {"filePath": "CLAUDE.md"},
                        "output": "...",
                    },
                },
            }
        ),
        title="opencode",
        state=state,
    )
    translate_opencode_event(
        _text_event("Files listed below.", "prt_b"), title="opencode", state=state
    )
    events = translate_opencode_event(
        _decode_event(
            {"type": "step_finish", "sessionID": "ses_t955", "part": {"reason": "stop"}}
        ),
        title="opencode",
        state=state,
    )
    completed = events[-1]
    assert isinstance(completed, CompletedEvent)
    assert "CLAUDE.md.Files" not in completed.answer
    assert completed.answer == "I'll read CLAUDE.md.\n\nFiles listed below."


def test_translate_repeated_text_part_id_replaces_not_duplicates() -> None:
    """#955: a re-emitted part (same part.id) updates in place, no duplicate."""
    state = OpenCodeStreamState(session_id="ses_t955", emitted_started=True)
    translate_opencode_event(
        _text_event("Draft", "prt_a"), title="opencode", state=state
    )
    translate_opencode_event(
        _text_event("Draft, revised", "prt_a"), title="opencode", state=state
    )
    translate_opencode_event(
        _text_event("Tail", "prt_b"), title="opencode", state=state
    )
    assert state.last_text == "Draft, revised\n\nTail"


def test_translate_text_parts_without_id_are_separated() -> None:
    """#955: parts with no id are still treated as distinct parts."""
    state = OpenCodeStreamState(session_id="ses_t955", emitted_started=True)
    translate_opencode_event(_text_event("One.", None), title="opencode", state=state)
    translate_opencode_event(_text_event("Two.", None), title="opencode", state=state)
    assert state.last_text == "One.\n\nTwo."


def test_translate_accumulates_cost_across_steps() -> None:
    """Cost and tokens accumulate across multiple step_finish events."""
    state = OpenCodeStreamState()
    state.session_id = "ses_cost_test"
    state.emitted_started = True

    # First step (tool-calls, not final)
    translate_opencode_event(
        _decode_event(
            {
                "type": "step_finish",
                "sessionID": "ses_cost_test",
                "part": {
                    "reason": "tool-calls",
                    "cost": 0.003,
                    "tokens": {
                        "input": 500,
                        "output": 50,
                        "reasoning": 0,
                        "cache": {"read": 100, "write": 0},
                    },
                },
            }
        ),
        title="opencode",
        state=state,
    )

    # Second step (final)
    events = translate_opencode_event(
        _decode_event(
            {
                "type": "step_finish",
                "sessionID": "ses_cost_test",
                "part": {
                    "reason": "stop",
                    "cost": 0.002,
                    "tokens": {
                        "input": 600,
                        "output": 30,
                        "reasoning": 10,
                        "cache": {"read": 200, "write": 50},
                    },
                },
            }
        ),
        title="opencode",
        state=state,
    )

    assert len(events) == 1
    completed = events[0]
    assert isinstance(completed, CompletedEvent)
    assert completed.usage is not None
    assert completed.usage["total_cost_usd"] == pytest.approx(0.005)
    assert completed.usage["usage"]["input_tokens"] == 1100
    assert completed.usage["usage"]["output_tokens"] == 80
    assert completed.usage["usage"]["reasoning_tokens"] == 10
    assert completed.usage["usage"]["cache_read_tokens"] == 300
    assert completed.usage["usage"]["cache_write_tokens"] == 50


def test_translate_no_cost_produces_no_usage() -> None:
    """When step_finish has no cost/token data, usage is None."""
    state = OpenCodeStreamState()
    state.session_id = "ses_nocost"
    state.emitted_started = True

    events = translate_opencode_event(
        _decode_event(
            {
                "type": "step_finish",
                "sessionID": "ses_nocost",
                "part": {"reason": "stop"},
            }
        ),
        title="opencode",
        state=state,
    )

    completed = events[0]
    assert isinstance(completed, CompletedEvent)
    assert completed.usage is None


def test_translate_zero_cost_with_tokens_renders_usage() -> None:
    """#316: OpenCode must not hide token usage when cost is zero (free tier)."""
    state = OpenCodeStreamState()
    state.session_id = "ses_freetier"
    state.emitted_started = True

    events = translate_opencode_event(
        _decode_event(
            {
                "type": "step_finish",
                "sessionID": "ses_freetier",
                "part": {
                    "reason": "stop",
                    "tokens": {"input": 100, "output": 10},
                    "cost": 0.0,
                },
            }
        ),
        title="opencode",
        state=state,
    )

    completed = events[0]
    assert isinstance(completed, CompletedEvent)
    assert completed.usage is not None
    # Cost omitted when zero, but tokens must still render.
    assert "total_cost_usd" not in completed.usage
    assert completed.usage["usage"]["input_tokens"] == 100
    assert completed.usage["usage"]["output_tokens"] == 10


def test_translate_tool_use_completed() -> None:
    state = OpenCodeStreamState()
    state.session_id = "ses_test123"
    state.emitted_started = True

    events = translate_opencode_event(
        _decode_event(
            {
                "type": "tool_use",
                "sessionID": "ses_test123",
                "part": {
                    "id": "prt_123",
                    "callID": "call_abc",
                    "tool": "bash",
                    "state": {
                        "status": "completed",
                        "input": {"command": "ls -la"},
                        "output": "file1.txt\nfile2.txt",
                        "title": "List files",
                        "metadata": {"exit": 0},
                    },
                },
            }
        ),
        title="opencode",
        state=state,
    )

    assert len(events) == 1
    action_event = events[0]
    assert isinstance(action_event, ActionEvent)
    assert action_event.phase == "completed"
    assert action_event.action.kind == "command"
    assert action_event.action.title == "List files"
    assert action_event.ok is True


def test_translate_tool_use_with_error() -> None:
    state = OpenCodeStreamState()
    state.session_id = "ses_test123"
    state.emitted_started = True

    events = translate_opencode_event(
        _decode_event(
            {
                "type": "tool_use",
                "sessionID": "ses_test123",
                "part": {
                    "id": "prt_123",
                    "callID": "call_abc",
                    "tool": "bash",
                    "state": {
                        "status": "completed",
                        "input": {"command": "exit 1"},
                        "output": "error",
                        "title": "Run failing command",
                        "metadata": {"exit": 1},
                    },
                },
            }
        ),
        title="opencode",
        state=state,
    )

    assert len(events) == 1
    action_event = events[0]
    assert isinstance(action_event, ActionEvent)
    assert action_event.phase == "completed"
    assert action_event.ok is False


def test_translate_tool_use_read_title_wraps_path() -> None:
    state = OpenCodeStreamState()
    state.session_id = "ses_test123"
    state.emitted_started = True
    path = Path.cwd() / "src" / "untether" / "runners" / "opencode.py"

    events = translate_opencode_event(
        _decode_event(
            {
                "type": "tool_use",
                "sessionID": "ses_test123",
                "part": {
                    "id": "prt_123",
                    "callID": "call_abc",
                    "tool": "read",
                    "state": {
                        "status": "completed",
                        "input": {"filePath": str(path)},
                        "output": "file contents",
                        "title": "src/untether/runners/opencode.py",
                    },
                },
            }
        ),
        title="opencode",
        state=state,
    )

    assert len(events) == 1
    action_event = events[0]
    assert isinstance(action_event, ActionEvent)
    assert action_event.action.kind == "tool"
    assert action_event.action.title == "`src/untether/runners/opencode.py`"


def test_translate_error_fixture() -> None:
    state = OpenCodeStreamState()
    events: list = []
    for event in _load_fixture("opencode_stream_error.jsonl"):
        events.extend(translate_opencode_event(event, title="opencode", state=state))

    started = next(evt for evt in events if isinstance(evt, StartedEvent))
    completed = next(evt for evt in events if isinstance(evt, CompletedEvent))

    assert completed.ok is False
    assert completed.error == "Rate limit exceeded"
    assert completed.resume == started.resume


def test_translate_step_start_with_meta() -> None:
    state = OpenCodeStreamState()
    meta = {"model": "openai/gpt-5.2"}
    events = translate_opencode_event(
        _decode_event(
            {
                "type": "step_start",
                "sessionID": "ses_meta_test",
                "part": {"id": "prt_1", "sessionID": "ses_meta_test"},
            }
        ),
        title="opencode",
        state=state,
        meta=meta,
    )
    assert len(events) == 1
    assert isinstance(events[0], StartedEvent)
    assert events[0].meta == {"model": "openai/gpt-5.2"}


def test_translate_step_start_no_meta() -> None:
    state = OpenCodeStreamState()
    events = translate_opencode_event(
        _decode_event(
            {
                "type": "step_start",
                "sessionID": "ses_no_meta",
                "part": {"id": "prt_1", "sessionID": "ses_no_meta"},
            }
        ),
        title="opencode",
        state=state,
    )
    assert len(events) == 1
    assert isinstance(events[0], StartedEvent)
    assert events[0].meta is None


def test_step_finish_tool_calls_does_not_complete() -> None:
    state = OpenCodeStreamState()
    state.session_id = "ses_test123"
    state.emitted_started = True

    events = translate_opencode_event(
        _decode_event(
            {
                "type": "step_finish",
                "sessionID": "ses_test123",
                "part": {
                    "reason": "tool-calls",
                    "tokens": {"input": 100, "output": 10},
                },
            }
        ),
        title="opencode",
        state=state,
    )

    assert len(events) == 0


def test_build_args_new_session() -> None:
    runner = OpenCodeRunner(opencode_cmd="opencode", model="claude-sonnet")
    args = runner.build_args("hello world", None, state=OpenCodeStreamState())

    assert args == [
        "run",
        "--format",
        "json",
        "--model=claude-sonnet",
    ]


def test_build_args_with_resume() -> None:
    runner = OpenCodeRunner(opencode_cmd="opencode")
    token = ResumeToken(engine=ENGINE, value="ses_abc123")
    args = runner.build_args("continue", token, state=OpenCodeStreamState())

    assert args == [
        "run",
        "--format",
        "json",
        "--session=ses_abc123",
    ]


def test_prompt_goes_on_stdin_1781() -> None:
    runner = OpenCodeRunner(opencode_cmd="opencode")
    payload = runner.stdin_payload('say "hi"', None, state=OpenCodeStreamState())
    assert payload == b'say "hi"'


@pytest.mark.anyio
async def test_run_serializes_same_session() -> None:
    runner = OpenCodeRunner(opencode_cmd="opencode")
    gate = anyio.Event()
    in_flight = 0
    max_in_flight = 0

    async def run_stub(*_args, **_kwargs):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await gate.wait()
            yield CompletedEvent(
                engine=ENGINE,
                resume=ResumeToken(engine=ENGINE, value="ses_test"),
                ok=True,
                answer="ok",
            )
        finally:
            in_flight -= 1

    runner.run_impl = run_stub  # type: ignore[assignment]

    async def drain(prompt: str, resume: ResumeToken | None) -> None:
        async for _event in runner.run(prompt, resume):
            pass

    token = ResumeToken(engine=ENGINE, value="ses_test")
    async with anyio.create_task_group() as tg:
        tg.start_soon(drain, "a", token)
        tg.start_soon(drain, "b", token)
        await anyio.lowlevel.checkpoint()
        gate.set()
    assert max_in_flight == 1


# ---------------------------------------------------------------------------
# Issue #146 — error events with no prior text should show error message
# ---------------------------------------------------------------------------


def test_error_event_no_prior_text_uses_error_message() -> None:
    """When Error arrives with no prior Text events, answer must contain error text."""
    state = OpenCodeStreamState()
    state.session_id = "ses_err"
    state.emitted_started = True

    events = translate_opencode_event(
        _decode_event(
            {
                "type": "error",
                "sessionID": "ses_err",
                "error": "Rate limit exceeded",
            }
        ),
        title="opencode",
        state=state,
    )
    assert len(events) == 1
    completed = events[0]
    assert isinstance(completed, CompletedEvent)
    assert completed.ok is False
    assert completed.answer != ""
    assert "Rate limit" in completed.answer


def test_process_error_no_prior_text_leaves_answer_empty() -> None:
    """#1686: with no assistant text the failure goes in ``error`` only; the
    bridge renders it once (an answer copy printed it twice)."""
    runner = OpenCodeRunner(opencode_cmd="opencode")
    state = OpenCodeStreamState()
    resume = ResumeToken(engine=ENGINE, value="ses_fake")
    events = runner.process_error_events(
        1,
        resume=resume,
        found_session=None,
        state=state,
        stderr_lines=["Error: Session not found"],
    )
    completed = next(e for e in events if isinstance(e, CompletedEvent))
    assert completed.answer == ""
    assert "opencode failed" in (completed.error or "")
    assert "Session not found" in (completed.error or "")


def test_process_error_keeps_prior_assistant_text() -> None:
    runner = OpenCodeRunner(opencode_cmd="opencode")
    state = OpenCodeStreamState()
    state.last_text = "partial answer"
    events = runner.process_error_events(
        1, resume=None, found_session=None, state=state
    )
    completed = next(e for e in events if isinstance(e, CompletedEvent))
    assert completed.answer == "partial answer"


def test_stream_end_no_session_no_text_leaves_answer_empty() -> None:
    """#1686: the no-session failure goes in ``error`` only."""
    runner = OpenCodeRunner(opencode_cmd="opencode")
    state = OpenCodeStreamState()
    resume = ResumeToken(engine=ENGINE, value="ses_fake")
    events = runner.stream_end_events(resume=resume, found_session=None, state=state)
    completed = next(e for e in events if isinstance(e, CompletedEvent))
    assert completed.answer == ""
    assert "no session_id" in (completed.error or "")


def test_stream_end_no_result_no_text_leaves_answer_empty() -> None:
    """#1686: the no-result failure goes in ``error`` only."""
    runner = OpenCodeRunner(opencode_cmd="opencode")
    state = OpenCodeStreamState()
    found = ResumeToken(engine=ENGINE, value="ses_fake")
    events = runner.stream_end_events(resume=None, found_session=found, state=state)
    completed = next(e for e in events if isinstance(e, CompletedEvent))
    assert completed.answer == ""
    assert "without a result event" in (completed.error or "")


# --- #150: OpenCode empty body fallback to last_tool_error ---


def test_translate_stop_no_text_falls_back_to_tool_error() -> None:
    """StepFinish reason=stop with no Text events uses last_tool_error."""
    state = OpenCodeStreamState(session_id="ses_test")
    state.last_tool_error = "file not found: /nonexistent/path.txt"
    event = opencode_schema.StepFinish(part={"reason": "stop"})
    events = translate_opencode_event(event, title="opencode", state=state)
    completed = next(e for e in events if isinstance(e, CompletedEvent))
    assert completed.ok is True
    assert completed.answer == "file not found: /nonexistent/path.txt"


def test_translate_stop_with_text_ignores_tool_error() -> None:
    """StepFinish reason=stop prefers last_text over last_tool_error."""
    state = OpenCodeStreamState(session_id="ses_test")
    state.last_text = "Here are the files"
    state.last_tool_error = "some earlier error"
    event = opencode_schema.StepFinish(part={"reason": "stop"})
    events = translate_opencode_event(event, title="opencode", state=state)
    completed = next(e for e in events if isinstance(e, CompletedEvent))
    assert completed.answer == "Here are the files"


def test_translate_tool_error_status_captures_last_tool_error() -> None:
    """ToolUse error status populates state.last_tool_error."""
    from untether.model import Action

    state = OpenCodeStreamState(session_id="ses_test")
    state.pending_actions["tool_1"] = Action(
        id="tool_1", kind="tool", title="read", detail={}
    )
    event = opencode_schema.ToolUse(
        part={
            "id": "tool_1",
            "state": {
                "status": "error",
                "error": "ENOENT: /nonexistent/path.txt",
            },
        },
    )
    translate_opencode_event(event, title="opencode", state=state)
    assert state.last_tool_error == "ENOENT: /nonexistent/path.txt"


def test_stream_end_saw_step_finish_no_text_falls_back_to_tool_error() -> None:
    """stream_end_events with saw_step_finish and no text uses last_tool_error."""
    runner = OpenCodeRunner(opencode_cmd="opencode")
    session = ResumeToken(engine=ENGINE, value="ses_test")
    state = OpenCodeStreamState(saw_step_finish=True)
    state.last_tool_error = "permission denied"
    events = runner.stream_end_events(resume=None, found_session=session, state=state)
    completed = next(e for e in events if isinstance(e, CompletedEvent))
    assert completed.answer == "permission denied"


# ---------------------------------------------------------------------------
# decode_error_events: unsupported event type visibility (#183)
# ---------------------------------------------------------------------------


class TestDecodeErrorEvents:
    """Verify that unsupported OpenCode event types produce visible warnings."""

    def _runner(self) -> OpenCodeRunner:
        return OpenCodeRunner(opencode_cmd="opencode")

    def test_unsupported_type_emits_warning_event(self) -> None:
        """DecodeError with extractable type produces a visible ActionEvent."""
        runner = self._runner()
        state = OpenCodeStreamState()
        raw = '{"type": "question", "sessionID": "ses_test"}'
        error = msgspec.DecodeError("Invalid type")
        events = runner.decode_error_events(raw=raw, line=raw, error=error, state=state)
        assert len(events) == 1
        event = events[0]
        assert isinstance(event, ActionEvent)
        assert "question" in event.message

    def test_unsupported_type_permission(self) -> None:
        """Permission event type also surfaces as warning."""
        runner = self._runner()
        state = OpenCodeStreamState()
        raw = '{"type": "permission", "sessionID": "ses_test"}'
        error = msgspec.DecodeError("Invalid type")
        events = runner.decode_error_events(raw=raw, line=raw, error=error, state=state)
        assert len(events) == 1
        assert isinstance(events[0], ActionEvent)
        assert "permission" in events[0].message

    def test_unextractable_type_returns_empty(self) -> None:
        """DecodeError with no extractable type returns [] (existing behaviour)."""
        runner = self._runner()
        state = OpenCodeStreamState()
        raw = "not valid json at all"
        error = msgspec.DecodeError("Invalid JSON")
        events = runner.decode_error_events(raw=raw, line=raw, error=error, state=state)
        assert events == []

    def test_missing_type_field_returns_empty(self) -> None:
        """Valid JSON but no 'type' field returns []."""
        runner = self._runner()
        state = OpenCodeStreamState()
        raw = '{"sessionID": "ses_test", "data": "something"}'
        error = msgspec.DecodeError("Missing type tag")
        events = runner.decode_error_events(raw=raw, line=raw, error=error, state=state)
        assert events == []

    def test_non_decode_error_delegates_to_super(self) -> None:
        """Non-DecodeError exceptions use the base class handler."""
        runner = self._runner()
        state = OpenCodeStreamState()
        raw = '{"type": "step_start"}'
        error = ValueError("something else")
        events = runner.decode_error_events(raw=raw, line=raw, error=error, state=state)
        assert len(events) == 1
        assert isinstance(events[0], ActionEvent)

    def test_note_seq_increments(self) -> None:
        """Each unsupported event increments note_seq for unique IDs."""
        runner = self._runner()
        state = OpenCodeStreamState()
        raw1 = '{"type": "question"}'
        raw2 = '{"type": "reasoning"}'
        error = msgspec.DecodeError("Invalid")
        e1 = runner.decode_error_events(raw=raw1, line=raw1, error=error, state=state)
        e2 = runner.decode_error_events(raw=raw2, line=raw2, error=error, state=state)
        assert isinstance(e1[0], ActionEvent)
        assert isinstance(e2[0], ActionEvent)
        assert e1[0].action.id != e2[0].action.id
        assert state.note_seq == 2


# --- _read_opencode_default_model tests ---


def test_read_opencode_default_model_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / ".config" / "opencode" / "opencode.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"model": "openai/gpt-5.2"}))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert _read_opencode_default_model() == "openai/gpt-5.2"


def test_read_opencode_default_model_missing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert _read_opencode_default_model() is None


def test_read_opencode_default_model_invalid_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / ".config" / "opencode" / "opencode.json"
    config.parent.mkdir(parents=True)
    config.write_text("not valid json")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert _read_opencode_default_model() is None


def test_read_opencode_default_model_empty_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / ".config" / "opencode" / "opencode.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"model": ""}))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert _read_opencode_default_model() is None


def test_read_opencode_default_model_no_model_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / ".config" / "opencode" / "opencode.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"other": "value"}))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert _read_opencode_default_model() is None


def test_build_runner_falls_back_to_opencode_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / ".config" / "opencode" / "opencode.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"model": "openai/gpt-4o"}))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    runner = build_runner({}, tmp_path / "untether.toml")
    assert runner.model == "openai/gpt-4o"
    assert runner.session_title == "openai/gpt-4o"


def test_build_runner_prefers_untether_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / ".config" / "opencode" / "opencode.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"model": "openai/gpt-4o"}))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    runner = build_runner(
        {"model": "anthropic/claude-sonnet"}, tmp_path / "untether.toml"
    )
    assert runner.model == "anthropic/claude-sonnet"


def test_build_runner_no_opencode_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    runner = build_runner({}, tmp_path / "untether.toml")
    assert runner.model is None
    assert runner.session_title == "opencode"


# ---------------------------------------------------------------------------
# #970: OpenCode v2 (@opencode/cli) version guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("1.14.33\n", (1, 14, 33)),
        ("2.0.23", (2, 0, 23)),
        ("opencode 2.0.23\nextra", (2, 0, 23)),
        ("opencode v2.0.24\n", (2, 0, 24)),  # real @opencode/cli 2.0.24 output
        ("v1.18.4", (1, 18, 4)),
        ("", None),
        ("not a version", None),
    ],
)
def test_parse_opencode_version(output: str, expected) -> None:
    from untether.runners.opencode import parse_opencode_version

    assert parse_opencode_version(output) == expected


def _fake_opencode_bin(tmp_path: Path) -> Path:
    """A fake ``opencode`` that records each spawn and emits a v1 run."""
    marker = tmp_path / "spawned"
    script = tmp_path / "opencode"
    script.write_text(
        "#!/bin/sh\n"
        f'echo spawn >> "{marker}"\n'
        "echo '"
        '{"type":"step_start","sessionID":"ses_v1ok","part":{}}'
        "'\n"
        "echo '"
        '{"type":"text","sessionID":"ses_v1ok","part":{"id":"p1","text":"ok"}}'
        "'\n"
        "echo '"
        '{"type":"step_finish","sessionID":"ses_v1ok","part":{"reason":"stop"}}'
        "'\n"
    )
    script.chmod(0o755)
    return script


@pytest.mark.anyio
async def test_run_refuses_opencode_v2_without_spawning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#970: a 2.x CLI fails fast with a clear message and never spawns `run`."""
    from untether.runner import prespawn_blocked_reason
    from untether.runners import opencode as opencode_mod

    script = _fake_opencode_bin(tmp_path)
    monkeypatch.setattr(opencode_mod, "_probe_opencode_version", lambda path: "2.0.23")
    runner = OpenCodeRunner(opencode_cmd=str(script))
    resume = ResumeToken(engine=ENGINE, value="ses_keepme")

    events = [evt async for evt in runner.run("hello", resume)]

    assert len(events) == 1
    completed = events[0]
    assert isinstance(completed, CompletedEvent)
    assert completed.ok is False
    assert completed.error is not None
    assert "OpenCode 2.0.23" in completed.error
    assert "opencode-ai@1" in completed.error
    assert completed.resume == resume
    # Guard block: the chat's saved session must not be auto-cleared (#838).
    assert prespawn_blocked_reason(completed.usage) == "unsupported_version"
    assert not (tmp_path / "spawned").exists()


@pytest.mark.anyio
async def test_run_allows_opencode_v1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#970: a 1.x CLI runs as before."""
    from untether.runners import opencode as opencode_mod

    script = _fake_opencode_bin(tmp_path)
    monkeypatch.setattr(opencode_mod, "_probe_opencode_version", lambda path: "1.14.33")
    runner = OpenCodeRunner(opencode_cmd=str(script))

    events = [evt async for evt in runner.run("hello", None)]

    assert isinstance(events[0], StartedEvent)
    assert isinstance(events[-1], CompletedEvent)
    assert events[-1].ok is True
    assert events[-1].answer == "ok"
    assert (tmp_path / "spawned").exists()


@pytest.mark.anyio
async def test_run_unknown_opencode_version_fails_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#970: a failed/unparsable probe never blocks a run (logged instead)."""
    from structlog.testing import capture_logs

    from untether.runners import opencode as opencode_mod

    script = _fake_opencode_bin(tmp_path)
    monkeypatch.setattr(opencode_mod, "_probe_opencode_version", lambda path: None)
    runner = OpenCodeRunner(opencode_cmd=str(script))

    with capture_logs() as logs:
        events = [evt async for evt in runner.run("hello", None)]

    assert isinstance(events[-1], CompletedEvent)
    assert events[-1].ok is True
    assert any(e["event"] == "opencode.version.unknown" for e in logs)


def test_opencode_version_probe_cached_per_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#970: one --version probe per (binary, mtime); an upgrade re-probes."""
    import os

    from untether.runners import opencode as opencode_mod

    script = _fake_opencode_bin(tmp_path)
    calls: list[str] = []

    def probe(path: str) -> str:
        calls.append(path)
        return "1.14.33"

    monkeypatch.setattr(opencode_mod, "_probe_opencode_version", probe)
    assert opencode_mod.opencode_cli_version(str(script)) == "1.14.33"
    assert opencode_mod.opencode_cli_version(str(script)) == "1.14.33"
    assert len(calls) == 1

    st = script.stat()
    os.utime(script, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert opencode_mod.opencode_cli_version(str(script)) == "1.14.33"
    assert len(calls) == 2


def test_opencode_version_unresolvable_command_is_unknown() -> None:
    from untether.runners import opencode as opencode_mod

    assert opencode_mod.opencode_cli_version("definitely-not-opencode-xyz") is None


def test_opencode_version_probe_failure_not_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#970: a failed probe re-probes next time instead of sticking."""
    from untether.runners import opencode as opencode_mod

    script = _fake_opencode_bin(tmp_path)
    results = iter([None, "2.0.23"])
    monkeypatch.setattr(
        opencode_mod, "_probe_opencode_version", lambda path: next(results)
    )
    assert opencode_mod.opencode_cli_version(str(script)) is None
    assert opencode_mod.opencode_cli_version(str(script)) == "2.0.23"


# ── #1241: OpenCode gets a filtered environment ────────────────────────────


def _opencode_env() -> dict[str, str]:
    runner = OpenCodeRunner(opencode_cmd="opencode")
    env = runner.env(state=runner.new_state("hi", None))
    assert env is not None
    return env


def test_opencode_env_drops_canary(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    leaks = ("ZZ_CANARY_SECRET", "MY_WEBHOOK_SECRET", "DATABASE_URL", "X_TOKEN")
    for name in leaks:
        monkeypatch.setenv(name, "leak")
    env = _opencode_env()
    for name in leaks:
        assert name not in env
    assert env["PATH"] == os.environ["PATH"]


def test_opencode_env_keeps_opencode_and_provider_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kept = {
        "HOME": "/home/u",  # auth.json lives in ~/.local/share/opencode
        "XDG_DATA_HOME": "/home/u/.local/share",
        "OPENCODE_CONFIG": "/c.json",
        "OPENCODE_PERMISSION": "{}",
        "OPENROUTER_API_KEY": "k",  # D1: the *_API_KEY suffix rule
        "AWS_ACCESS_KEY_ID": "k",  # D1: the 1.19.6 provider snapshot
        "AWS_PROFILE": "dev",
        "GOOGLE_VERTEX_PROJECT": "p",
        "HF_TOKEN": "k",
        "HTTPS_PROXY": "http://p:3128",
        "NO_PROXY": "localhost",
        "NODE_EXTRA_CA_CERTS": "/ca.pem",
    }
    for name, value in kept.items():
        monkeypatch.setenv(name, value)
    env = _opencode_env()
    assert {k: env.get(k) for k in kept} == kept


def test_opencode_env_honours_user_extras(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "untether.toml"
    config.write_text(
        '[transports.telegram]\nbot_token = "tok"\nchat_id = 123\n'
        "allow_any_user = true\n\n[security]\n"
        'env_extra_allow = ["MY_PROVIDER_SECRET"]\n'
        'env_extra_prefix_allow = ["VAULT_"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("UNTETHER_CONFIG_PATH", str(config))
    monkeypatch.setenv("MY_PROVIDER_SECRET", "k")
    monkeypatch.setenv("VAULT_TOKEN", "v")
    env = _opencode_env()
    assert env["MY_PROVIDER_SECRET"] == "k"
    assert env["VAULT_TOKEN"] == "v"


def test_opencode_env_then_apply_run_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from untether.context import RunContext
    from untether.utils.env_policy import apply_run_env

    monkeypatch.setenv("UNTETHER__TRANSPORTS__TELEGRAM__BOT_TOKEN", "t")
    monkeypatch.setenv("UNTETHER_RUN_ID", "stale")
    ctx = RunContext(trigger_source="cron:c", run_id="r")
    env = apply_run_env(_opencode_env(), ctx)
    assert env is not None
    assert env["UNTETHER_TRIGGER"] == "cron:c"
    assert env["UNTETHER_RUN_ID"] == "r"
    assert not any(k.startswith("UNTETHER__") for k in env)


def test_opencode_env_logs_dropped_names_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from structlog.testing import capture_logs

    from untether.utils.env_policy import _reset_log_latch_for_tests

    _reset_log_latch_for_tests()
    monkeypatch.setenv("ZZ_CANARY_SECRET", "leak-value")
    try:
        with capture_logs() as logs:
            _opencode_env()
            _opencode_env()
    finally:
        _reset_log_latch_for_tests()
    dropped = [r for r in logs if r.get("event") == "env_policy.dropped"]
    assert len(dropped) == 1
    assert dropped[0]["engine"] == "opencode"
    assert "ZZ_CANARY_SECRET" in dropped[0]["names"]
    assert "leak-value" not in repr(dropped[0])


# ---------------------------------------------------------------------------
# #1384: an auto-rejected permission is not the answer
# ---------------------------------------------------------------------------

_PERMISSION_STDERR = (
    "\x1b[1;33m!\x1b[0m permission requested: external_directory "
    "(/nonexistent/file/*); auto-rejecting"
)


def _run_permission_fixture(
    runner: OpenCodeRunner, *, stderr: str | None
) -> list[CompletedEvent]:
    state = OpenCodeStreamState()
    if stderr is not None:
        runner.on_stderr_line(stderr, state=state, proc=None)
    events = []
    for event in _load_fixture("opencode_permission_auto_rejected.jsonl"):
        events.extend(translate_opencode_event(event, title="opencode", state=state))
    assert not any(isinstance(e, CompletedEvent) for e in events)
    session = ResumeToken(engine=ENGINE, value="ses_permreject01")
    return [
        e
        for e in runner.stream_end_events(
            resume=None, found_session=session, state=state
        )
        if isinstance(e, CompletedEvent)
    ]


def test_permission_auto_rejected_ends_as_error_with_note() -> None:
    runner = OpenCodeRunner(opencode_cmd="opencode")
    [completed] = _run_permission_fixture(runner, stderr=_PERMISSION_STDERR)
    assert completed.ok is False
    assert "user rejected" not in completed.answer
    assert "`external_directory` (`/nonexistent/file/*`)" in completed.answer
    assert "opencode.json" in completed.answer
    assert completed.error == completed.answer
    assert completed.resume == ResumeToken(engine=ENGINE, value="ses_permreject01")


def test_permission_auto_rejected_without_stderr_detail() -> None:
    runner = OpenCodeRunner(opencode_cmd="opencode")
    [completed] = _run_permission_fixture(runner, stderr=None)
    assert completed.ok is False
    assert completed.answer.startswith("OpenCode needed permission, and")


def test_permission_rejected_with_text_keeps_answer() -> None:
    """The model explained the refusal itself: keep its text as a success."""
    state = OpenCodeStreamState(session_id="ses_test", permission_rejected=True)
    state.last_text = "I couldn't read that file."
    event = opencode_schema.StepFinish(part={"reason": "stop"})
    [completed] = translate_opencode_event(event, title="opencode", state=state)
    assert completed.ok is True
    assert completed.answer == "I couldn't read that file."


def test_permission_rejected_stop_without_text_is_error() -> None:
    state = OpenCodeStreamState(session_id="ses_test", permission_rejected=True)
    event = opencode_schema.StepFinish(part={"reason": "stop"})
    [completed] = translate_opencode_event(event, title="opencode", state=state)
    assert completed.ok is False
    assert "opencode run" in completed.answer


def test_other_tool_error_still_falls_back_ok() -> None:
    """#150 behaviour is unchanged for errors that are not a rejection."""
    runner = OpenCodeRunner(opencode_cmd="opencode")
    state = OpenCodeStreamState(saw_step_finish=True)
    runner.on_stderr_line("some unrelated stderr", state=state, proc=None)
    state.last_tool_error = "ENOENT: no such file"
    session = ResumeToken(engine=ENGINE, value="ses_test")
    [completed] = runner.stream_end_events(
        resume=None, found_session=session, state=state
    )
    assert completed.ok is True
    assert completed.answer == "ENOENT: no such file"
    assert state.rejected_permission is None


# ---------------------------------------------------------------------------
# #1518: an unknown model reaches us as UnknownError "Unexpected server error"
# (captured from OpenCode 1.19.6, 2026-12-09)
# ---------------------------------------------------------------------------

_UNKNOWN_MODEL_ERROR = {
    "type": "error",
    "sessionID": "ses_bad_model",
    "error": {
        "name": "UnknownError",
        "data": {
            "message": "Unexpected server error. Check server logs for details.",
            "ref": "err_c2d71df4",
        },
    },
}


def test_unknown_error_with_model_override_gets_model_hint() -> None:
    from untether.runner import ERROR_EXPLAINED_KEY
    from untether.runners.run_options import EngineRunOptions, apply_run_options

    runner = OpenCodeRunner(opencode_cmd="opencode")
    with apply_run_options(EngineRunOptions(model="openai/gpt-nonexistent-9")):
        state = runner.new_state("hi", None)
    [completed] = translate_opencode_event(
        _decode_event(_UNKNOWN_MODEL_ERROR), title="opencode", state=state
    )
    assert isinstance(completed, CompletedEvent)
    # The error stays OpenCode's own text; the hint follows it in the answer.
    assert completed.error == "Unexpected server error. Check server logs for details."
    answer = completed.answer
    assert answer.startswith("Unexpected server error.")
    assert "openai/gpt-nonexistent-9" in answer
    assert "opencode models" in answer
    assert "/model clear" in answer
    assert (completed.usage or {}).get(ERROR_EXPLAINED_KEY) is True


def test_unknown_error_after_output_keeps_send_again_hint() -> None:
    """A mid-run UnknownError on a model that already answered isn't a bad id."""
    from untether.runner import ERROR_EXPLAINED_KEY
    from untether.runners.run_options import EngineRunOptions, apply_run_options

    runner = OpenCodeRunner(opencode_cmd="opencode")
    with apply_run_options(EngineRunOptions(model="openai/gpt-6.1-sol")):
        state = runner.new_state("hi", None)
    state.last_text = "partial answer"
    [completed] = translate_opencode_event(
        _decode_event(_UNKNOWN_MODEL_ERROR), title="opencode", state=state
    )
    assert isinstance(completed, CompletedEvent)
    assert "opencode models" not in completed.answer
    assert not (completed.usage or {}).get(ERROR_EXPLAINED_KEY)


def test_unknown_error_without_model_override_is_unchanged() -> None:
    from untether.runner import ERROR_EXPLAINED_KEY

    runner = OpenCodeRunner(opencode_cmd="opencode")
    state = runner.new_state("hi", None)
    [completed] = translate_opencode_event(
        _decode_event(_UNKNOWN_MODEL_ERROR), title="opencode", state=state
    )
    assert isinstance(completed, CompletedEvent)
    assert completed.error == "Unexpected server error. Check server logs for details."
    assert not (completed.usage or {}).get(ERROR_EXPLAINED_KEY)


# ---------------------------------------------------------------------------
# #1520: apply_patch lists its files natively in state.metadata.files
# (shape captured from OpenCode 1.19.6 with openai/gpt-6.1-sol, 2026-12-09)
# ---------------------------------------------------------------------------

_APPLY_PATCH_EVENT = {
    "type": "tool_use",
    "sessionID": "ses_patch",
    "part": {
        "id": "prt_1",
        "type": "tool",
        "callID": "call_patch",
        "tool": "apply_patch",
        "state": {
            "status": "completed",
            "input": {
                "patchText": "*** Begin Patch\n*** Update File: /repo/a.py\n@@\n"
                "-    return 1\n+    return 2\n*** Add File: /repo/b.py\n"
                "+X = 1\n*** End Patch"
            },
            "output": "Success. Updated the following files:\nM a.py\nA b.py",
            "title": "Success. Updated the following files:\nM a.py\nA b.py",
            "metadata": {
                "diff": "...",
                "files": [
                    {
                        "filePath": "/repo/a.py",
                        "relativePath": "a.py",
                        "type": "update",
                        "patch": "...",
                        "additions": 1,
                        "deletions": 1,
                    },
                    {
                        "filePath": "/repo/b.py",
                        "relativePath": "b.py",
                        "type": "add",
                        "patch": "...",
                        "additions": 1,
                        "deletions": 0,
                    },
                    {
                        "filePath": "/repo/old.py",
                        "relativePath": "new.py",
                        "type": "move",
                        "movePath": "/repo/new.py",
                    },
                ],
                "diagnostics": {},
                "truncated": False,
            },
        },
    },
}


def test_apply_patch_is_a_file_change_with_native_changes() -> None:
    [event] = translate_opencode_event(
        _decode_event(_APPLY_PATCH_EVENT), title="opencode", state=OpenCodeStreamState()
    )
    assert isinstance(event, ActionEvent)
    assert event.ok is True
    assert event.action.kind == "file_change"
    assert "Success" not in event.action.title
    assert event.action.detail["changes"] == [
        {"path": "/repo/a.py", "kind": "update"},
        {"path": "/repo/b.py", "kind": "add"},
        {"path": "/repo/new.py", "kind": "move"},
    ]


def test_apply_patch_error_without_files_keeps_tool_name_title() -> None:
    payload = json.loads(json.dumps(_APPLY_PATCH_EVENT))
    payload["part"]["state"] = {
        "status": "error",
        "input": {"patchText": "*** Begin Patch\n*** End Patch"},
        "error": "patch rejected: empty patch",
    }
    [event] = translate_opencode_event(
        _decode_event(payload), title="opencode", state=OpenCodeStreamState()
    )
    assert isinstance(event, ActionEvent)
    assert event.ok is False
    assert event.action.kind == "file_change"
    assert event.action.title == "apply_patch"
    assert "changes" not in event.action.detail


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("session_project", "chat_project", "refused"),
    [
        ("weather", "mine", True),
        ("weather", None, True),
        ("mine", "mine", False),
        (None, "mine", False),  # not run by this process, or no project
    ],
)
async def test_resume_of_another_projects_session_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    session_project: str | None,
    chat_project: str | None,
    refused: bool,
) -> None:
    """``opencode run`` did the work in the session's folder, reported nothing
    and never exited: the card stayed on "working"."""
    from untether import live_sessions
    from untether.context import RunContext
    from untether.runner import JsonlSubprocessRunner
    from untether.runner_bridge import _plain_prespawn_refusal
    from untether.runners import opencode as opencode_mod
    from untether.utils.paths import reset_run_context, set_run_context

    spawned: list[str] = []

    async def spawn(self, prompt, resume):
        spawned.append(prompt)
        yield StartedEvent(engine=ENGINE, resume=resume)

    monkeypatch.setattr(opencode_mod, "_probe_opencode_version", lambda path: "1.19.6")
    monkeypatch.setattr(JsonlSubprocessRunner, "run_impl", spawn)
    monkeypatch.setattr(
        live_sessions, "_SESSION_OWNER", type(live_sessions._SESSION_OWNER)()
    )
    token = set_run_context(RunContext(project=session_project))
    live_sessions.record_session_owner(ENGINE, "ses_1", 1)
    reset_run_context(token)

    token = set_run_context(RunContext(project=chat_project) if chat_project else None)
    try:
        runner = OpenCodeRunner(opencode_cmd="opencode")
        resume = ResumeToken(engine=ENGINE, value="ses_1")
        events = [evt async for evt in runner.run("hello", resume)]
    finally:
        reset_run_context(token)

    assert spawned == ([] if refused else ["hello"])
    if refused:
        (completed,) = events
        assert isinstance(completed, CompletedEvent)
        assert "another project, /weather." in (completed.error or "")
        assert _plain_prespawn_refusal(completed.usage) == "session_other_project"
