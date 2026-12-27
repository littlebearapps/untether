from __future__ import annotations

import itertools
import os
import sys
import time
from pathlib import Path

import anyio
import pytest

from untether.backends import EngineConfig
from untether.config import ConfigError
from untether.events import EventFactory
from untether.model import ActionEvent, CompletedEvent, StartedEvent
from untether.runners.codex import (
    CodexRunner,
    _AgentMessageSummary,
    _format_change_summary,
    _normalize_change_list,
    _parse_reconnect_message,
    _select_final_answer,
    _short_tool_name,
    _summarize_todo_list,
    _summarize_tool_result,
    _todo_title,
    build_runner,
    find_exec_only_flag,
    translate_codex_event,
)
from untether.schemas import codex as codex_schema


def test_codex_helper_functions() -> None:
    assert find_exec_only_flag(["--json"]) == "--json"
    assert find_exec_only_flag(["--output-schema=foo"]) == "--output-schema=foo"
    assert find_exec_only_flag(["--model", "gpt-4"]) is None

    assert _parse_reconnect_message("Reconnecting... 2/5") == (2, 5)
    assert _parse_reconnect_message("Reconnecting... x/y") is None
    assert _parse_reconnect_message("nope") is None

    assert _short_tool_name("docs", "search") == "docs.search"
    assert _short_tool_name(None, "search") == "search"
    assert _short_tool_name(None, None) == "tool"

    summary = _summarize_tool_result({"content": ["hi"], "structured": {"ok": True}})
    assert summary == {"content_blocks": 1, "has_structured": True}
    summary = _summarize_tool_result({"content": "hello", "structured_content": None})
    assert summary == {"content_blocks": 1, "has_structured": False}
    assert _summarize_tool_result({"other": 1}) is None

    changes = [
        codex_schema.FileUpdateChange(path="a.txt", kind="update"),
        {"path": "b.txt", "kind": "delete"},
        {"path": ""},
    ]
    assert _normalize_change_list(changes) == [
        {"path": "a.txt", "kind": "update"},
        {"path": "b.txt", "kind": "delete"},
    ]
    assert _format_change_summary(changes) == "a.txt, b.txt"
    assert _format_change_summary([{"path": ""}]) == "1 files"


def test_summarize_todo_list_and_title() -> None:
    items = [
        codex_schema.TodoItem(text="first", completed=True),
        codex_schema.TodoItem(text="next", completed=False),
        {"text": "later", "completed": False},
    ]
    summary = _summarize_todo_list(items)
    assert summary.done == 1
    assert summary.total == 3
    assert summary.next_text == "next"
    assert _todo_title(summary) == "todo 1/3: next"

    done_summary = _summarize_todo_list([{"text": "done", "completed": True}])
    assert _todo_title(done_summary) == "todo 1/1: done"
    assert _todo_title(_summarize_todo_list("nope")) == "todo"


def test_select_final_answer() -> None:
    assert (
        _select_final_answer(
            [
                _AgentMessageSummary(text="working", phase="commentary"),
                _AgentMessageSummary(text="done", phase="final_answer"),
            ]
        )
        == "done"
    )

    assert (
        _select_final_answer(
            [
                _AgentMessageSummary(text="first", phase=None),
                _AgentMessageSummary(text="second", phase=None),
            ]
        )
        == "second"
    )

    assert (
        _select_final_answer([_AgentMessageSummary(text="working", phase="commentary")])
        is None
    )
    assert (
        _select_final_answer(
            [_AgentMessageSummary(text="intermediate", phase="foobar")]
        )
        is None
    )


def test_translate_codex_events_for_items() -> None:
    factory = EventFactory("codex")
    event = codex_schema.ItemStarted(
        item=codex_schema.WebSearchItem(id="w1", query="query")
    )
    out = translate_codex_event(event, title="Codex", factory=factory)
    assert len(out) == 1
    assert isinstance(out[0], ActionEvent)
    assert out[0].action.kind == "web_search"
    assert out[0].phase == "started"

    event = codex_schema.ItemCompleted(
        item=codex_schema.WebSearchItem(id="w1", query="query")
    )
    out = translate_codex_event(event, title="Codex", factory=factory)
    assert isinstance(out[0], ActionEvent)
    assert out[0].phase == "completed"
    assert out[0].ok is True

    event = codex_schema.ItemStarted(
        item=codex_schema.ReasoningItem(id="r1", text="thinking")
    )
    out = translate_codex_event(event, title="Codex", factory=factory)
    assert isinstance(out[0], ActionEvent)
    assert out[0].action.kind == "note"
    assert out[0].action.title == "thinking"

    event = codex_schema.ItemCompleted(
        item=codex_schema.AgentMessageItem(
            id="m1",
            text="working",
            phase="commentary",
        )
    )
    out = translate_codex_event(event, title="Codex", factory=factory)
    assert isinstance(out[0], ActionEvent)
    assert out[0].action.kind == "note"
    assert out[0].action.title == "working"
    assert out[0].phase == "completed"
    assert out[0].ok is True

    event = codex_schema.ItemUpdated(
        item=codex_schema.TodoListItem(
            id="t1",
            items=[
                codex_schema.TodoItem(text="todo one", completed=False),
                codex_schema.TodoItem(text="todo two", completed=True),
            ],
        )
    )
    out = translate_codex_event(event, title="Codex", factory=factory)
    assert isinstance(out[0], ActionEvent)
    assert out[0].action.detail["done"] == 1
    assert out[0].action.detail["total"] == 2
    assert "todo 1/2" in out[0].action.title

    started = codex_schema.ItemStarted(
        item=codex_schema.ErrorItem(id="e1", message="boom")
    )
    assert translate_codex_event(started, title="Codex", factory=factory) == []

    completed = codex_schema.ItemCompleted(
        item=codex_schema.ErrorItem(id="e1", message="boom")
    )
    out = translate_codex_event(completed, title="Codex", factory=factory)
    assert isinstance(out[0], ActionEvent)
    assert out[0].action.kind == "warning"
    # #987: a non-fatal warning, not a failed step.
    assert out[0].ok is True
    assert out[0].level == "warning"
    assert out[0].action.title == "⚠️ boom"
    assert out[0].message == "boom"


def test_translate_codex_thread_started() -> None:
    factory = EventFactory("codex")
    event = codex_schema.ThreadStarted(thread_id="sess-1")
    out = translate_codex_event(event, title="Codex", factory=factory)
    assert len(out) == 1
    assert isinstance(out[0], StartedEvent)
    assert out[0].resume.value == "sess-1"


def test_translate_codex_thread_started_with_meta() -> None:
    factory = EventFactory("codex")
    event = codex_schema.ThreadStarted(thread_id="sess-2")
    meta = {"model": "o3-pro"}
    out = translate_codex_event(event, title="Codex", factory=factory, meta=meta)
    assert len(out) == 1
    assert isinstance(out[0], StartedEvent)
    assert out[0].meta == {"model": "o3-pro"}


def test_translate_codex_thread_started_no_meta() -> None:
    factory = EventFactory("codex")
    event = codex_schema.ThreadStarted(thread_id="sess-3")
    out = translate_codex_event(event, title="Codex", factory=factory)
    assert len(out) == 1
    assert isinstance(out[0], StartedEvent)
    assert out[0].meta is None


def test_codex_runner_translate_reconnect_message() -> None:
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    state = runner.new_state("hi", None)
    event = codex_schema.StreamError(message="Reconnecting... 2/3")
    out = runner.translate(event, state=state, resume=None, found_session=None)
    assert len(out) == 1
    assert isinstance(out[0], ActionEvent)
    assert out[0].phase == "updated"
    assert out[0].action.detail["attempt"] == 2
    assert out[0].action.detail["max"] == 3


# Captured from codex 0.160 with a `[project]` table in ~/.codex/config.toml:
# the same warning arrives twice under two item ids.
_CONFIG_WARNING_987 = (
    "Codex is ignoring 1 unrecognized configuration setting. Check for typos or"
    " deprecated settings.\n  user (/home/u/.codex/config.toml): `project` is"
    " ignored."
)


def test_987_config_warning_renders_once_as_warning() -> None:
    """#987: Codex's non-fatal config warning is one ⚠️ row, not two ✗ rows."""
    import json

    from untether.markdown import format_action_line

    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    state = runner.new_state("hi", None)
    lines = [
        {"type": "thread.started", "thread_id": "t-987"},
        {
            "type": "item.completed",
            "item": {"id": "item_0", "type": "error", "message": _CONFIG_WARNING_987},
        },
        {
            "type": "item.completed",
            "item": {"id": "item_1", "type": "error", "message": _CONFIG_WARNING_987},
        },
        {"type": "turn.started"},
    ]
    events = []
    for line in lines:
        data = codex_schema.decode_event(json.dumps(line))
        events.extend(
            runner.translate(data, state=state, resume=None, found_session=None)
        )

    warnings = [
        e for e in events if isinstance(e, ActionEvent) and e.action.kind == "warning"
    ]
    assert len(warnings) == 1
    warning = warnings[0]
    assert warning.ok is True
    assert warning.level == "warning"
    rendered = format_action_line(
        warning.action, warning.phase, warning.ok, command_width=200
    )
    assert rendered.startswith("⚠️ Codex is ignoring")
    assert "✗" not in rendered


def test_987_distinct_warnings_both_render() -> None:
    """#987: only an identical repeat is dropped."""
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    state = runner.new_state("hi", None)
    out = []
    for i, msg in enumerate(["first warning", "second warning", "first warning"]):
        data = codex_schema.ItemCompleted(
            item=codex_schema.ErrorItem(id=f"item_{i}", message=msg)
        )
        out.extend(runner.translate(data, state=state, resume=None, found_session=None))
    assert [e.message for e in out if isinstance(e, ActionEvent)] == [
        "first warning",
        "second warning",
    ]


def test_1066_warning_row_hides_home_and_host_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1066: a Codex ⚠️ row never shows a home path (``/home/<user>/…``):
    home → ``~``, the project → relative, other absolute paths ``[path]``,
    URLs ``[url]``."""
    from untether.markdown import format_action_line
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    home = tmp_path / "home" / "alice"
    project = tmp_path / "srv" / "proj"
    monkeypatch.setenv("HOME", str(home))
    message = (
        "Codex is ignoring 1 unrecognized configuration setting. Check for typos"
        f" or deprecated settings.\n  user ({home}/.codex/config.toml): `project`"
        f" is ignored.\n  project ({project}/.codex/config.toml): ok\n"
        " system (/etc/codex/config.toml) see https://example.invalid/x?token=abc"
        " and ~/.codex/config.toml or /help"
    )
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    state = runner.new_state("hi", None)
    data = codex_schema.ItemCompleted(
        item=codex_schema.ErrorItem(id="item_0", message=message)
    )
    token = set_run_base_dir(project)
    try:
        (event,) = runner.translate(data, state=state, resume=None, found_session=None)
    finally:
        reset_run_base_dir(token)
    assert isinstance(event, ActionEvent)
    rendered = format_action_line(
        event.action, event.phase, event.ok, command_width=500
    )
    for text in (rendered, event.message or "", str(event.action.detail)):
        assert str(home) not in text
        assert str(tmp_path) not in text
        assert "token=abc" not in text
    assert "user (~/.codex/config.toml): `project` is ignored." in event.message
    assert "project (.codex/config.toml): ok" in event.message
    assert "system ([path]) see [url]" in event.message
    assert "~/.codex/config.toml or /help" in event.message


def test_codex_runner_process_and_stream_end_events() -> None:
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    state = runner.new_state("hi", None)

    out = runner.process_error_events(2, resume=None, found_session=None, state=state)
    assert len(out) == 2
    completed = out[-1]
    assert isinstance(completed, CompletedEvent)
    assert completed.ok is False

    end = runner.stream_end_events(resume=None, found_session=None, state=state)
    assert len(end) == 1
    end_event = end[0]
    assert isinstance(end_event, CompletedEvent)
    assert end_event.ok is False

    started = translate_codex_event(
        codex_schema.ThreadStarted(thread_id="sess-2"),
        title="Codex",
        factory=EventFactory("codex"),
    )[0]
    assert isinstance(started, StartedEvent)
    end = runner.stream_end_events(
        resume=None,
        found_session=started.resume,
        state=state,
    )
    end_event = end[0]
    assert isinstance(end_event, CompletedEvent)
    assert end_event.ok is True


def test_codex_build_runner_configs(tmp_path: Path) -> None:
    cfg: EngineConfig = {}
    runner = build_runner(cfg, tmp_path)
    assert isinstance(runner, CodexRunner)
    assert runner.extra_args == ["-c", "notify=[]"]

    cfg = {"extra_args": ["--foo"], "profile": "Demo"}
    runner = build_runner(cfg, tmp_path)
    assert isinstance(runner, CodexRunner)
    assert runner.extra_args[-2:] == ["--profile", "Demo"]
    assert runner.session_title == "Demo"

    with pytest.raises(ConfigError):
        build_runner({"extra_args": ["--json"]}, tmp_path)

    with pytest.raises(ConfigError):
        build_runner({"extra_args": ["--foo", 1]}, tmp_path)

    with pytest.raises(ConfigError):
        build_runner({"profile": 123}, tmp_path)


# --- #830: safe-mode footer + argv-rejection diagnostics ---


def test_codex_meta_permission_mode_safe_unchanged() -> None:
    from untether.runners.run_options import EngineRunOptions, apply_run_options

    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    state = runner.new_state("hi", None)
    with apply_run_options(EngineRunOptions(permission_mode="safe")):
        out = runner.translate(
            codex_schema.ThreadStarted(thread_id="sess-safe"),
            state=state,
            resume=None,
            found_session=None,
        )
    started = out[0]
    assert isinstance(started, StartedEvent)
    assert started.meta is not None
    assert started.meta["permissionMode"] == "safe"


_CLAP_UNTRUSTED = [
    "error: invalid value 'untrusted' for '--ask-for-approval <APPROVAL_POLICY>'",
    "  [possible values: on-request, never]",
]


def test_process_error_events_logs_argv_rejected() -> None:
    from structlog.testing import capture_logs

    from untether.runners.run_options import EngineRunOptions, apply_run_options

    runner = CodexRunner(codex_cmd="codex", extra_args=["-c", "notify=[]"])
    state = runner.new_state("hi", None)
    with apply_run_options(EngineRunOptions(permission_mode="safe")):
        runner.build_args("hi", None, state=state)
    with capture_logs() as logs:
        out = runner.process_error_events(
            2,
            resume=None,
            found_session=None,
            state=state,
            stderr_lines=list(_CLAP_UNTRUSTED),
        )
    events = [e["event"] for e in logs]
    assert "codex.argv.rejected" in events
    assert "codex.process.failed" in events
    rejected = next(e for e in logs if e["event"] == "codex.argv.rejected")
    assert rejected["log_level"] == "error"
    assert rejected["rc"] == 2
    assert rejected["first_error_line"].startswith("error: invalid value 'untrusted'")
    assert rejected["args"][:2] == ["-c", "notify=[]"]
    completed = out[-1]
    assert isinstance(completed, CompletedEvent)
    assert "invalid value 'untrusted'" in (completed.error or "")


def test_process_error_events_argv_rejected_unexpected_argument() -> None:
    from structlog.testing import capture_logs

    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    state = runner.new_state("hi", None)
    with capture_logs() as logs:
        runner.process_error_events(
            2,
            resume=None,
            found_session=None,
            state=state,
            stderr_lines=["error: unexpected argument '--full-auto' found"],
        )
    rejected = [e for e in logs if e["event"] == "codex.argv.rejected"]
    assert len(rejected) == 1
    assert rejected[0]["args"] is None  # build_args never ran for this state


def test_process_error_events_no_argv_event_for_api_errors() -> None:
    from structlog.testing import capture_logs

    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    state = runner.new_state("hi", None)
    with capture_logs() as logs:
        runner.process_error_events(
            1,
            resume=None,
            found_session=None,
            state=state,
            stderr_lines=["stream error: 500"],
        )
        # rc=2 without a clap line is not an argv rejection either.
        runner.process_error_events(
            2,
            resume=None,
            found_session=None,
            state=state,
            stderr_lines=["stream error: 500"],
        )
    events = [e["event"] for e in logs]
    assert "codex.argv.rejected" not in events
    assert events.count("codex.process.failed") == 2


# --- #419: web-search titles + five usage fields -----------------------------


def _ws(phase: str, **fields: object) -> codex_schema.ThreadEvent:
    item = codex_schema.WebSearchItem(**fields)  # type: ignore[arg-type]
    if phase == "started":
        return codex_schema.ItemStarted(item=item)
    return codex_schema.ItemCompleted(item=item)


def _translate_one(event: codex_schema.ThreadEvent) -> ActionEvent:
    out = translate_codex_event(event, title="Codex", factory=EventFactory("codex"))
    assert len(out) == 1
    assert isinstance(out[0], ActionEvent)
    return out[0]


def test_web_search_started_empty_query_placeholder() -> None:
    evt = _translate_one(
        _ws("started", id="ws_abc", query="", action={"type": "other"})
    )
    assert evt.phase == "started"
    assert evt.action.title == "web search"
    assert evt.action.detail["action_type"] == "other"
    assert evt.action.detail["query"] == ""


@pytest.mark.parametrize(
    ("fields", "title", "action_type"),
    [
        (
            {"query": "", "action": {"type": "search", "query": "codex release"}},
            "codex release",
            "search",
        ),
        (
            {"query": "", "action": {"type": "search", "queries": ["a", "b"]}},
            "a · b",
            "search",
        ),
        (
            {
                "query": "",
                "action": {"type": "search", "queries": ["a", "b", "c", "d", "e"]},
            },
            "a · b · c (+2 more)",
            "search",
        ),
        (
            {"query": "", "action": {"type": "open_page", "url": "https://x.io/r"}},
            "https://x.io/r",
            "open_page",
        ),
        (
            {
                "query": "",
                "action": {
                    "type": "find_in_page",
                    "url": "https://x.io/r",
                    "pattern": "pat",
                },
            },
            '"pat" in https://x.io/r',
            "find_in_page",
        ),
        ({"query": "legacy query"}, "legacy query", "search"),
        ({"query": "", "action": {"type": "brand_new"}}, "web search", "other"),
    ],
)
def test_web_search_completed_title_from_action(
    fields: dict[str, object], title: str, action_type: str
) -> None:
    evt = _translate_one(_ws("completed", id="ws", **fields))
    assert evt.phase == "completed"
    assert evt.ok is True
    assert evt.action.title == title
    assert evt.action.detail["action_type"] == action_type


def test_web_search_started_and_completed_share_action_id() -> None:
    started = _translate_one(
        _ws("started", id="ws_abc", query="", action={"type": "other"})
    )
    completed = _translate_one(
        _ws(
            "completed",
            id="ws_abc",
            query="q",
            action={"type": "search", "query": "q"},
        )
    )
    assert started.action.id == completed.action.id == "ws_abc"


def test_web_search_detail_has_result_count_not_results() -> None:
    evt = _translate_one(
        _ws(
            "completed",
            id="ws",
            query="q",
            action={"type": "open_page", "url": "https://x.io"},
            results=[{"url": "https://x.io", "content": "big"}, {"url": "y"}],
        )
    )
    assert evt.action.detail["result_count"] == 2
    assert evt.action.detail["url"] == "https://x.io"
    assert "results" not in evt.action.detail


def test_turn_completed_usage_carries_five_fields() -> None:
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    state = runner.new_state("hi", None)
    event = codex_schema.TurnCompleted(
        usage=codex_schema.Usage(
            input_tokens=100,
            cached_input_tokens=40,
            output_tokens=20,
            cache_write_input_tokens=5,
            reasoning_output_tokens=7,
        )
    )
    out = runner.translate(event, state=state, resume=None, found_session=None)
    completed = out[-1]
    assert isinstance(completed, CompletedEvent)
    assert completed.usage is not None
    assert completed.usage["reasoning_output_tokens"] == 7
    assert completed.usage["cache_write_input_tokens"] == 5


# --- #1240: untrusted project-local config (stderr-only warning) -----------

_UNTRUSTED_STDERR_1240 = (
    "warning: Untrusted project-local configuration is disabled. Run `codex exec"
    " --trust` to allow project configuration and MCP servers for this and"
    " future chats.\n"
)

_STREAM_1240: list[dict] = [
    {"type": "thread.started", "thread_id": "t-1240"},
    {"type": "turn.started"},
    {
        "type": "item.completed",
        "item": {"id": "item_0", "type": "agent_message", "text": "OK"},
    },
    {
        "type": "turn.completed",
        "usage": {"input_tokens": 1, "cached_input_tokens": 0, "output_tokens": 1},
    },
]


def _run_lines_1240(runner: CodexRunner, state, lines: list[dict]) -> list:
    import json

    events: list = []
    for line in lines:
        data = codex_schema.decode_event(json.dumps(line))
        events.extend(
            runner.translate(data, state=state, resume=None, found_session=None)
        )
    return events


def _untrusted_rows(events: list) -> list[ActionEvent]:
    return [
        e
        for e in events
        if isinstance(e, ActionEvent) and e.action.id == "codex.untrusted_project"
    ]


def test_1240_untrusted_stderr_sets_flag_and_logs_once() -> None:
    from structlog.testing import capture_logs

    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    state = runner.new_state("hi", None)
    with capture_logs() as logs:
        runner.on_stderr_line("some other stderr line\n", state=state, proc=None)
        assert state.untrusted_project_config is False
        runner.on_stderr_line(_UNTRUSTED_STDERR_1240, state=state, proc=None)
        runner.on_stderr_line(_UNTRUSTED_STDERR_1240, state=state, proc=None)
    assert state.untrusted_project_config is True
    assert [e["event"] for e in logs].count("codex.project_config_untrusted") == 1


def test_1240_flag_before_thread_started_row_follows_started() -> None:
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    state = runner.new_state("hi", None)
    runner.on_stderr_line(_UNTRUSTED_STDERR_1240, state=state, proc=None)
    events = _run_lines_1240(runner, state, _STREAM_1240)

    assert isinstance(events[0], StartedEvent)
    assert isinstance(events[-1], CompletedEvent)
    rows = _untrusted_rows(events)
    assert len(rows) == 1
    assert events[1] is rows[0]
    row = rows[0]
    assert row.ok is True
    assert row.level == "warning"
    assert row.action.kind == "warning"
    assert row.action.title.startswith("⚠️")
    assert "trust_level" in row.action.title
    assert "--trust" not in row.action.title


def test_1240_flag_after_thread_started_row_before_completed() -> None:
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    state = runner.new_state("hi", None)
    events = _run_lines_1240(runner, state, _STREAM_1240[:3])
    runner.on_stderr_line(_UNTRUSTED_STDERR_1240, state=state, proc=None)
    events += _run_lines_1240(runner, state, _STREAM_1240[3:])

    assert isinstance(events[0], StartedEvent)
    assert isinstance(events[-1], CompletedEvent)
    rows = _untrusted_rows(events)
    assert len(rows) == 1
    assert events[-2] is rows[0]


def test_1240_flag_after_thread_started_row_before_turn_failed() -> None:
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    state = runner.new_state("hi", None)
    events = _run_lines_1240(runner, state, _STREAM_1240[:2])
    runner.on_stderr_line(_UNTRUSTED_STDERR_1240, state=state, proc=None)
    events += _run_lines_1240(
        runner, state, [{"type": "turn.failed", "error": {"message": "boom"}}]
    )

    assert isinstance(events[-1], CompletedEvent)
    assert events[-1].ok is False
    rows = _untrusted_rows(events)
    assert len(rows) == 1
    assert events[-2] is rows[0]


def test_1240_no_row_without_flag() -> None:
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    state = runner.new_state("hi", None)
    events = _run_lines_1240(runner, state, _STREAM_1240)
    assert _untrusted_rows(events) == []
    assert not any(
        isinstance(e, ActionEvent) and e.action.kind == "warning" for e in events
    )


# ── #1241: Codex exec gets a filtered environment ──────────────────────────


def _codex_env() -> dict[str, str]:
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    env = runner.env(state=runner.new_state("hi", None))
    assert env is not None
    return env


def test_codex_env_drops_canary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZZ_CANARY_SECRET", "leak")
    monkeypatch.setenv("STRIPE_API_KEY", "leak")
    monkeypatch.setenv("MY_WEBHOOK_SECRET", "leak")  # a user-named secret_env
    env = _codex_env()
    for name in ("ZZ_CANARY_SECRET", "STRIPE_API_KEY", "MY_WEBHOOK_SECRET"):
        assert name not in env
    assert env["PATH"] == os.environ["PATH"]


def test_codex_env_keeps_codex_names(monkeypatch: pytest.MonkeyPatch) -> None:
    kept = {
        "HOME": "/home/u",  # the ChatGPT login lives in ~/.codex
        "CODEX_HOME": "/srv/codex",
        "CODEX_API_KEY": "k",
        "CODEX_CA_CERTIFICATE": "/ca.pem",
        "OPENAI_API_KEY": "k",
        "OPENAI_IDENTITY_TOKEN_FILE": "/tok",
        "HTTPS_PROXY": "http://p:3128",
        "no_proxy": "localhost",
        "SSL_CERT_FILE": "/ca.pem",
        "SSL_CERT_DIR": "/certs",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/bus",
        "RUST_LOG": "info",
    }
    for name, value in kept.items():
        monkeypatch.setenv(name, value)
    env = _codex_env()
    assert {k: env.get(k) for k in kept} == kept


def test_codex_env_honours_user_extras(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "untether.toml"
    config.write_text(
        '[transports.telegram]\nbot_token = "tok"\nchat_id = 123\n'
        "allow_any_user = true\n\n[security]\n"
        'env_extra_allow = ["MY_PROVIDER_KEY"]\n'
        'env_extra_prefix_allow = ["VAULT_"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("UNTETHER_CONFIG_PATH", str(config))
    monkeypatch.setenv("MY_PROVIDER_KEY", "k")
    monkeypatch.setenv("VAULT_TOKEN", "v")
    env = _codex_env()
    assert env["MY_PROVIDER_KEY"] == "k"
    assert env["VAULT_TOKEN"] == "v"


def test_codex_env_then_apply_run_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from untether.context import RunContext
    from untether.utils.env_policy import apply_run_env

    monkeypatch.setenv("UNTETHER__TRANSPORTS__TELEGRAM__BOT_TOKEN", "t")
    monkeypatch.setenv("UNTETHER_RUN_ID", "stale")
    ctx = RunContext(trigger_source="cron:c", run_id="r")
    env = apply_run_env(_codex_env(), ctx)
    assert env is not None
    assert env["UNTETHER_TRIGGER"] == "cron:c"
    assert env["UNTETHER_RUN_ID"] == "r"
    assert not any(k.startswith("UNTETHER__") for k in env)


def test_codex_env_logs_dropped_names_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from structlog.testing import capture_logs

    from untether.utils.env_policy import _reset_log_latch_for_tests

    _reset_log_latch_for_tests()
    monkeypatch.setenv("ZZ_CANARY_SECRET", "leak-value")
    try:
        with capture_logs() as logs:
            _codex_env()
            _codex_env()
    finally:
        _reset_log_latch_for_tests()
    dropped = [r for r in logs if r.get("event") == "env_policy.dropped"]
    assert len(dropped) == 1
    assert dropped[0]["engine"] == "codex"
    assert "ZZ_CANARY_SECRET" in dropped[0]["names"]
    assert "leak-value" not in repr(dropped[0])


def test_1240_completed_usage_carries_the_footer_flag() -> None:
    """The ⚠️ row isn't kept in the final, so the flag rides on usage."""
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    state = runner.new_state("hi", None)
    runner.on_stderr_line(_UNTRUSTED_STDERR_1240, state=state, proc=None)
    ok = _run_lines_1240(runner, state, _STREAM_1240)[-1]
    assert ok.usage["project_config_untrusted"] is True
    assert ok.usage["input_tokens"] == 1

    state = runner.new_state("hi", None)
    runner.on_stderr_line(_UNTRUSTED_STDERR_1240, state=state, proc=None)
    failed = _run_lines_1240(
        runner,
        state,
        [*_STREAM_1240[:2], {"type": "turn.failed", "error": {"message": "boom"}}],
    )[-1]
    assert failed.usage == {"project_config_untrusted": True}


def test_1240_no_footer_flag_without_warning() -> None:
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    state = runner.new_state("hi", None)
    ok = _run_lines_1240(runner, state, _STREAM_1240)[-1]
    assert "project_config_untrusted" not in (ok.usage or {})
    state = runner.new_state("hi", None)
    failed = _run_lines_1240(
        runner, state, [{"type": "turn.failed", "error": {"message": "boom"}}]
    )[-1]
    assert not failed.usage


# --- DEC-27 (#966/#846): background warm-up after the spawn -----------------


def test_on_spawned_starts_the_warm_up_with_the_run_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untether.runners import codex_reads
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    seen: list[tuple[object, str | None]] = []
    monkeypatch.setattr(
        codex_reads, "maybe_warm_up", lambda runner, cwd: seen.append((runner, cwd))
    )
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    token = set_run_base_dir(tmp_path)
    try:
        runner.on_spawned(state=runner.new_state("hi", None), pid=1)
    finally:
        reset_run_base_dir(token)
    assert seen == [(runner, str(tmp_path))]


# --- #1360: the exec footer model is Codex's own, or none ------------------


def _usage() -> codex_schema.Usage:
    return codex_schema.Usage(input_tokens=1, cached_input_tokens=0, output_tokens=1)


def _started_meta(
    runner: CodexRunner, options: object = None, cwd: Path | None = None
) -> dict | None:
    from untether.runners.run_options import apply_run_options
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    token = set_run_base_dir(cwd)
    try:
        with apply_run_options(options):  # type: ignore[arg-type]
            (started,) = runner.translate(
                codex_schema.ThreadStarted(thread_id="sess-m"),
                state=runner.new_state("hi", None),
                resume=None,
                found_session=None,
            )
    finally:
        reset_run_base_dir(token)
    assert isinstance(started, StartedEvent)
    return started.meta


def test_exec_footer_has_no_model_when_unknown() -> None:
    meta = _started_meta(CodexRunner(codex_cmd="codex", extra_args=[]))
    assert meta is None or "model" not in meta


def test_exec_footer_uses_the_cached_config_model_and_override_wins() -> None:
    from tests.test_codex_reads import seed_catalogue
    from untether.runners.run_options import EngineRunOptions

    seed_catalogue("/proj")
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    meta = _started_meta(runner, cwd=Path("/proj"))
    assert meta == {"model": "gpt-6.1-sol"}
    meta = _started_meta(runner, EngineRunOptions(model="gpt-6-luna"), Path("/proj"))
    assert meta == {"model": "gpt-6-luna"}
    # Another project's config wasn't read: no model, never a guess.
    meta = _started_meta(runner, cwd=Path("/elsewhere"))
    assert meta is None or "model" not in meta


def test_exec_footer_with_a_profile_shows_no_model() -> None:
    from tests.test_codex_reads import seed_catalogue

    seed_catalogue("/proj")
    runner = CodexRunner(codex_cmd="codex", extra_args=["--profile", "work"])
    meta = _started_meta(runner, cwd=Path("/proj"))
    assert meta is None or "model" not in meta


def test_late_model_meta_once_the_warm_up_landed() -> None:
    from tests.test_codex_reads import seed_catalogue
    from untether.model import ResumeToken
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    state = runner.new_state("hi", None)
    found = ResumeToken(engine="codex", value="sess-late")
    token = set_run_base_dir(Path("/proj"))
    try:
        runner.translate(
            codex_schema.ThreadStarted(thread_id="sess-late"),
            state=state,
            resume=None,
            found_session=None,
        )
        seed_catalogue("/proj")  # the warm-up read finishes mid-run
        out = runner.translate(
            codex_schema.TurnCompleted(usage=_usage()),
            state=state,
            resume=None,
            found_session=found,
        )
    finally:
        reset_run_base_dir(token)
    assert isinstance(out[0], StartedEvent)
    assert out[0].meta == {"model": "gpt-6.1-sol"} and out[0].resume == found
    assert isinstance(out[-1], CompletedEvent)
    assert sum(isinstance(e, CompletedEvent) for e in out) == 1


# --- #1747: the model of a resumed exec run ---------------------------------


def _resumed(
    runner: CodexRunner, *, cwd: str, model: str | None = None, last: bool = False
) -> tuple[list[str], list[str | None]]:
    """The argv of a resumed run, and every model its started events named
    (the catalogue for /late lands mid-run)."""
    from tests.test_codex_reads import seed_catalogue
    from untether.model import ResumeToken
    from untether.runners.run_options import EngineRunOptions, apply_run_options
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    sid = "019b66fc-64c2-7a71-81cd-081c504cfeb2"
    resume = ResumeToken(engine="codex", value="" if last else sid, is_continue=last)
    found = ResumeToken(engine="codex", value=sid)
    token = set_run_base_dir(Path(cwd))
    try:
        with apply_run_options(EngineRunOptions(model=model)):
            state = runner.new_state("hi", resume)
            args = runner.build_args("hi", resume, state=state)
            out = runner.translate(
                codex_schema.ThreadStarted(thread_id=sid),
                state=state,
                resume=resume,
                found_session=None,
            )
            seed_catalogue("/late")
            out += runner.translate(
                codex_schema.TurnCompleted(usage=_usage()),
                state=state,
                resume=resume,
                found_session=found,
            )
    finally:
        reset_run_base_dir(token)
    shown = [(e.meta or {}).get("model") for e in out if isinstance(e, StartedEvent)]
    return args, shown


@pytest.mark.parametrize("last", [False, True])
def test_1747_resume_passes_the_config_model_and_the_footer_names_it(
    last: bool,
) -> None:
    from tests.test_codex_reads import seed_catalogue

    seed_catalogue("/proj")
    runner = CodexRunner(codex_cmd="codex", extra_args=["-c", "notify=[]"])
    args, shown = _resumed(runner, cwd="/proj", last=last)
    # A root flag, before `exec`: `--model` is given once.
    assert [a for a in args if "model" in a] == ["--model=gpt-6.1-sol"]
    assert args.index("--model=gpt-6.1-sol") < args.index("exec")
    assert shown == ["gpt-6.1-sol"]


def test_1747_the_chats_model_still_wins_on_resume() -> None:
    from tests.test_codex_reads import seed_catalogue

    seed_catalogue("/proj")
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    args, shown = _resumed(runner, cwd="/proj", model="gpt-6-luna")
    assert [a for a in args if "model" in a] == ["--model=gpt-6-luna"]
    assert shown == ["gpt-6-luna"]


def test_1747_unknown_config_model_is_never_named_on_resume() -> None:
    """Codex keeps the thread's saved model then, so the config's model
    landing mid-run says nothing about what ran."""
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    args, shown = _resumed(runner, cwd="/late")
    assert not any("model" in a for a in args)
    assert shown == [None]


@pytest.mark.parametrize(
    "extra",
    [["--profile", "work"], ["-p", "work"], ["--model=mine"], ["-m", "mine"]],
)
def test_1747_a_profile_or_model_in_extra_args_is_left_alone(extra: list[str]) -> None:
    """Codex refuses a second `--model`, and the read can't see either flag."""
    from tests.test_codex_reads import seed_catalogue

    seed_catalogue("/proj")
    runner = CodexRunner(codex_cmd="codex", extra_args=extra)
    args, shown = _resumed(runner, cwd="/proj")
    assert args[: len(extra)] == extra and args[len(extra)] == "exec"
    assert shown == [None]


def test_1747_a_fresh_run_passes_no_model() -> None:
    from tests.test_codex_reads import seed_catalogue
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    seed_catalogue("/proj")
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    token = set_run_base_dir(Path("/proj"))
    try:
        args = runner.build_args("hi", None, state=runner.new_state("hi", None))
    finally:
        reset_run_base_dir(token)
    assert not any("model" in a for a in args)


class _ThreadModelCodex:
    """A stand-in ``codex`` that keeps a thread's model like the real one: an
    ``exec`` run without ``--model`` uses the saved one, and a bogus model
    fails. The answer is the model it ran on. ``app-server`` answers the
    config read (configured model: gpt-6.1-sol). ``hold("read")`` /
    ``hold("run")`` keep one or the other from finishing until ``let_go``."""

    SID = "019b66fc-64c2-7a71-81cd-081c504cfeb2"

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from tests.test_codex_reads import Fake
        from untether.runners import codex_app_server, codex_reads

        self.reads = Fake(tmp_path)
        self.saved = tmp_path / "saved-model"
        self.cmd = tmp_path / "codex"
        self.cmd.write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, sys, time\n"
            f"HERE, SID = pathlib.Path({str(tmp_path)!r}), {self.SID!r}\n"
            "def step(name):\n"
            "    (HERE / f'{name}-started').touch()\n"
            "    end = time.monotonic() + 20\n"
            "    while (HERE / f'{name}-held').exists() and time.monotonic() < end:\n"
            "        time.sleep(0.02)\n"
            "if 'app-server' in sys.argv:\n"
            "    step('read')\n"
            f"    os.execv({str(self.reads.cmd)!r}, sys.argv)\n"
            "sys.stdin.read()\n"
            "saved = HERE / 'saved-model'\n"
            "for arg in sys.argv:\n"
            "    if arg.startswith('--model='):\n"
            "        saved.write_text(arg[len('--model='):])\n"
            "model = saved.read_text()\n"
            "def out(line): print(json.dumps(line), flush=True)\n"
            "out({'type': 'thread.started', 'thread_id': SID})\n"
            "out({'type': 'turn.started'})\n"
            "step('run')\n"
            "if 'bogus' in model:\n"
            "    message = f\"The '{model}' model is not supported when using Codex\"\n"
            "    message += ' with a ChatGPT account.'\n"
            "    out({'type': 'turn.failed', 'error': {'message': message}})\n"
            "    sys.exit(1)\n"
            "out({'type': 'item.completed', 'item': "
            "{'id': 'm', 'type': 'agent_message', 'text': model}})\n"
            "out({'type': 'turn.completed', 'usage': {'input_tokens': 1,"
            " 'cached_input_tokens': 0, 'output_tokens': 1}})\n"
        )
        self.cmd.chmod(0o755)
        self.cwd = tmp_path
        self.runner = CodexRunner(codex_cmd=str(self.cmd), extra_args=[])
        monkeypatch.setattr(codex_reads, "WARMUP_ENABLED", True)
        monkeypatch.setattr(
            codex_app_server,
            "codex_app_server_support",
            lambda cmd: codex_app_server.AppServerSupport("0.179.0", ()),
        )

    def hold(self, step: str) -> None:
        (self.cwd / f"{step}-held").touch()

    def let_go(self, step: str) -> None:
        (self.cwd / f"{step}-held").unlink()

    async def started(self, step: str) -> None:
        with anyio.fail_after(10):
            while not (self.cwd / f"{step}-started").exists():
                await anyio.sleep(0.02)

    async def send(
        self, model: str | None = None, *, resume: bool = True
    ) -> tuple[CompletedEvent, str | None]:
        """One run: its completed event and the model its footer names."""
        from untether.model import ResumeToken
        from untether.runners.run_options import EngineRunOptions, apply_run_options
        from untether.utils.paths import reset_run_base_dir, set_run_base_dir

        token = set_run_base_dir(self.cwd)
        try:
            with apply_run_options(EngineRunOptions(model=model)):
                events = [
                    e
                    async for e in self.runner.run(
                        "hi",
                        ResumeToken(engine="codex", value=self.SID) if resume else None,
                    )
                ]
        finally:
            reset_run_base_dir(token)
        shown = [
            m
            for e in events
            if isinstance(e, StartedEvent) and (m := (e.meta or {}).get("model"))
        ]
        assert isinstance(events[-1], CompletedEvent)
        return events[-1], shown[-1] if shown else None

    def config_model(self) -> str | None:
        from untether.runners import codex_reads

        return codex_reads.peek_effective_model(str(self.cmd), str(self.cwd))

    @staticmethod
    async def reads_done() -> None:
        from untether.runners import codex_reads

        with anyio.fail_after(15):
            while codex_reads._WARM_TASKS:
                await anyio.sleep(0.02)


@pytest.mark.anyio
@pytest.mark.parametrize("cache", ["fresh", "expired", "empty", "unreadable"])
async def test_1747_model_clear_gets_a_thread_off_an_unusable_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cache: str
) -> None:
    """A bogus model fails; after ``/model clear`` the thread runs on the
    configured one, also more than an hour after the last read and straight
    after a restart. When Codex's config can't be read it stays on the bad
    model, so the footer names none and the hint also names `/new`."""
    from untether.error_hints import get_error_hint
    from untether.runners import codex_reads

    codex = _ThreadModelCodex(tmp_path, monkeypatch)
    failed, shown = await codex.send("gpt-bogus", resume=False)
    assert failed.ok is False and shown == "gpt-bogus"
    hint = get_error_hint(failed.error or "") or ""
    assert "/model clear" in hint and "/new" in hint
    await codex.reads_done()
    if cache == "expired":
        codex_reads._CATALOGUE.values = {
            key: (at - codex_reads.CATALOGUE_TTL_S - 1, value)
            for key, (at, value) in codex_reads._CATALOGUE.values.items()
        }
    elif cache != "fresh":
        codex_reads.reset_caches()
    if cache == "unreadable":
        codex.reads.cmd.write_text(f"#!{sys.executable}\n")

    after_clear, shown = await codex.send()
    if cache == "unreadable":
        assert after_clear.ok is False and shown is None
    else:
        assert (after_clear.ok, after_clear.answer) == (True, "gpt-6.1-sol")
        assert shown == "gpt-6.1-sol"
    await codex.reads_done()


@pytest.mark.anyio
async def test_1747_a_slow_config_read_never_holds_the_run_or_misnames_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run goes ahead after the bound, on the thread's saved model, and
    names none even though the read lands while it runs. Other chats go on
    meanwhile, and the next message has the value."""
    from untether.runners import codex_reads

    monkeypatch.setattr(codex_reads, "RESUME_READ_WAIT_S", 0.5)
    codex = _ThreadModelCodex(tmp_path, monkeypatch)
    codex.saved.write_text("gpt-6-luna")
    codex.hold("read")
    codex.hold("run")
    ticks: list[float] = []
    result: list[tuple[CompletedEvent, str | None]] = []

    async def other_chat() -> None:
        while True:
            ticks.append(time.monotonic())
            await anyio.sleep(0.02)

    async def send() -> None:
        result.append(await codex.send())

    async with anyio.create_task_group() as tg:
        tg.start_soon(other_chat)
        async with anyio.create_task_group() as turn:
            turn.start_soon(send)
            await codex.started("read")
            await codex.started("run")  # it didn't wait for the read
            codex.let_go("read")
            await codex.reads_done()
            # The read has landed, and the turn is still running.
            assert codex.config_model() == "gpt-6.1-sol" and not result
            codex.let_go("run")
        tg.cancel_scope.cancel()
    ((done, shown),) = result
    assert (done.answer, shown) == ("gpt-6-luna", None)
    assert max(b - a for a, b in itertools.pairwise(ticks)) < 0.4
    done, shown = await codex.send()
    assert (done.answer, shown) == ("gpt-6.1-sol", "gpt-6.1-sol")
    await codex.reads_done()


@pytest.mark.anyio
async def test_1747_cancel_while_the_config_is_read_starts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex = _ThreadModelCodex(tmp_path, monkeypatch)
    codex.hold("read")
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(codex.send)
            await codex.started("read")
            tg.cancel_scope.cancel()
    # The read is still held, so the cancel didn't wait for it.
    assert codex.config_model() is None
    codex.let_go("read")
    await codex.reads_done()
    assert codex.config_model() == "gpt-6.1-sol"
    assert codex.runner.last_pid is None  # no `codex exec` was started
    assert not (tmp_path / "run-started").exists()


@pytest.mark.anyio
async def test_1747_a_run_the_guard_refuses_starts_no_config_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#838: the guard comes before any spawn, the read's version and support
    probes included. It refuses the run once, with its own event."""
    from untether.model import ResumeToken
    from untether.runner import PRESPAWN_BLOCKED_KEY
    from untether.runners import codex_app_server, codex_reads

    codex = _ThreadModelCodex(tmp_path, monkeypatch)
    probes: list[str] = []
    checks: list[ResumeToken | None] = []

    async def version(cmd: str) -> str:
        probes.append("version")
        return "0.179.0"

    def support(cmd: str) -> codex_app_server.AppServerSupport:
        probes.append("support")
        return codex_app_server.AppServerSupport("0.179.0", ())

    def refuse(self: CodexRunner, resume: ResumeToken | None) -> CompletedEvent:
        checks.append(resume)
        return CompletedEvent(
            engine="codex",
            ok=False,
            answer="",
            resume=resume,
            error="full",
            usage={PRESPAWN_BLOCKED_KEY: "ram"},
        )

    monkeypatch.setattr(codex_reads, "_version", version)
    monkeypatch.setattr(codex_app_server, "codex_app_server_support", support)
    monkeypatch.setattr(CodexRunner, "_check_prespawn_ram_guard", refuse)
    done, _ = await codex.send()
    assert (done.usage or {})[PRESPAWN_BLOCKED_KEY] == "ram"
    assert done.resume == ResumeToken(engine="codex", value=codex.SID)
    assert probes == [] and len(checks) == 1
    assert codex.runner.last_pid is None


@pytest.mark.parametrize("where", ["user", "project", "parent"])
@pytest.mark.parametrize("change", ["edited", "restored", "removed", "added"])
def test_1747_a_changed_codex_config_is_not_outvoted_by_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, where: str
) -> None:
    """A thread started on the new configured model must not be moved back to
    the one read before the change: no model is passed or named until the read
    is repeated. ``restored``: an older file is put back."""
    from tests.test_codex_reads import seed_catalogue
    from untether.runners import codex_reads

    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home"))
    cwd = tmp_path / "repo" / "sub"
    folder = {
        "user": tmp_path / "home",
        "project": cwd / ".codex",
        "parent": tmp_path / "repo" / ".codex",
    }[where]
    cwd.mkdir(parents=True)
    folder.mkdir()
    config = folder / "config.toml"
    if change != "added":
        config.write_text('model = "gpt-6.1-sol"\n')
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    seed_catalogue(str(cwd))
    # Unchanged, or still without a file: the read is reused.
    args, _ = _resumed(runner, cwd=str(cwd))
    assert "--model=gpt-6.1-sol" in args

    if change == "removed":
        config.unlink()
    else:
        config.write_text('model = "gpt-6-luna"\n')
        when = time.time() + (-3600 if change == "restored" else 5)
        os.utime(config, (when, when))
    args, shown = _resumed(runner, cwd=str(cwd))
    assert not any("model" in a for a in args)
    assert shown == [None]
    # The next run therefore reads the config again.
    assert codex_reads.peek_catalogue("codex", str(cwd)) is None


def test_codex_mini_latest_is_gone() -> None:
    import untether.runners.codex as codex_mod
    from untether.telegram.commands.config import _ENGINE_MODEL_HINTS

    assert "codex-mini-latest" not in Path(codex_mod.__file__).read_text()
    assert _ENGINE_MODEL_HINTS["codex"] == "from Codex config"


# --- #423: Web search on exec ---------------------------------------------


@pytest.mark.parametrize(
    ("value", "flag"),
    [(True, 'web_search="live"'), (False, 'web_search="disabled"'), (None, None)],
)
def test_exec_web_search_flag_position(value: bool | None, flag: str | None) -> None:
    from untether.runners.run_options import EngineRunOptions, apply_run_options

    runner = CodexRunner(codex_cmd="codex", extra_args=["-c", 'web_search="cached"'])
    with apply_run_options(EngineRunOptions(web_search=value, reasoning="high")):
        args = runner.build_args("hi", None, state=runner.new_state("hi", None))
    exec_at = args.index("exec")
    if flag is None:
        assert args.count("-c") == 2  # the operator's -c and reasoning only
        assert 'web_search="cached"' in args
        return
    at = args.index(flag)
    assert args[at - 1] == "-c"
    # After the operator's extra_args (a later -c wins), before `exec`.
    assert args.index('web_search="cached"') < at < exec_at


# --- #1521: exec Full auto after Safe keeps the thread's read-only sandbox ---


def test_1521_full_auto_after_safe_warns_until_new(monkeypatch) -> None:
    from untether.runners import codex as codex_mod
    from untether.runners.run_options import EngineRunOptions, apply_run_options

    monkeypatch.setattr(codex_mod, "_READ_ONLY_THREADS", set())
    stream = [{**_STREAM_1240[0], "thread_id": "t-1521"}, *_STREAM_1240[1:]]

    def rows(mode: str | None, lines: list[dict]) -> list[ActionEvent]:
        runner = CodexRunner(codex_cmd="codex", extra_args=[])
        with apply_run_options(EngineRunOptions(permission_mode=mode)):
            events = _run_lines_1240(runner, runner.new_state("hi", None), lines)
        found = [
            e
            for e in events
            if isinstance(e, ActionEvent) and e.action.id == "codex.read_only_thread"
        ]
        if found:  # right after StartedEvent (3-event contract)
            assert isinstance(events[0], StartedEvent) and events[1] is found[0]
        # #1551: the final says it too.
        notes = (events[-1].usage or {}).get("session_notes")
        assert notes == ([e.action.title for e in found] or None)
        return found

    assert rows(None, stream) == []  # Full auto on a fresh thread: no row
    assert rows("safe", stream) == []  # Safe itself: no row
    after = rows(None, stream)  # Full auto resuming it: warned
    assert len(after) == 1 and "/new" in after[0].action.title
    assert after[0].action.kind == "warning"
    assert len(rows("auto", stream)) == 1  # still read-only, still warned
    # /new gives a different thread id: no row.
    assert rows(None, [{**stream[0], "thread_id": "t-new"}, *stream[1:]]) == []


@pytest.mark.parametrize("mode", [None, "safe"])
def test_1880_a_thread_left_in_plan_mode_says_so_on_exec(monkeypatch, mode) -> None:
    from untether.runners import codex_app_server
    from untether.runners.run_options import EngineRunOptions, apply_run_options

    monkeypatch.setattr(codex_app_server, "_PLAN_THREADS", {"t-1880"})
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    failed = {"type": "turn.failed", "error": {"message": "boom"}}
    for thread, end in (
        ("t-1880", _STREAM_1240[-1]),
        ("t-1880", failed),
        ("t-new", failed),
    ):
        stream = [{**_STREAM_1240[0], "thread_id": thread}, _STREAM_1240[1], end]
        with apply_run_options(EngineRunOptions(permission_mode=mode)):
            events = _run_lines_1240(runner, runner.new_state("hi", None), stream)
        notes = (events[-1].usage or {}).get("session_notes")
        if thread == "t-new":
            assert notes is None
            continue
        assert isinstance(events[0], StartedEvent)
        assert events[1].action.id == "codex.plan_thread"
        assert notes == [events[1].action.title]
        assert "Plan mode" in notes[0] and "/new" in notes[0] and len(notes[0]) <= 300
    codex_app_server._PLAN_THREADS.clear()


# --- #1525: unattended exec Safe run gets the read-only footer data ---------


@pytest.mark.parametrize(
    ("mode", "trigger", "marked"),
    [("safe", "cron:c", True), ("safe", None, False), (None, "cron:c", False)],
)
def test_1525_exec_safe_unattended_marks_usage(
    mode: str | None, trigger: str | None, marked: bool
) -> None:
    from untether.runners.run_options import EngineRunOptions, apply_run_options

    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    options = EngineRunOptions(permission_mode=mode, unattended_trigger=trigger)
    with apply_run_options(options):
        events = _run_lines_1240(runner, runner.new_state("hi", None), _STREAM_1240)
    completed = events[-1]
    assert isinstance(completed, CompletedEvent)
    unattended = (completed.usage or {}).get("unattended")
    if not marked:
        assert unattended is None
        return
    assert unattended == {
        "trigger": "cron:c",
        "mode": "safe",
        "denied": {},
        "read_only": "safe",
        "hint": 'set permission_mode = "auto" on the cron to let it make changes',
    }


def test_1525_exec_failed_turn_not_marked_read_only() -> None:
    # An auth/model failure isn't a failed write: no read-only footer data.
    from untether.runners.run_options import EngineRunOptions, apply_run_options

    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    failed = [
        _STREAM_1240[0],
        _STREAM_1240[1],
        {"type": "turn.failed", "error": {"message": "boom"}},
    ]
    options = EngineRunOptions(permission_mode="safe", unattended_trigger="cron:c")
    with apply_run_options(options):
        events = _run_lines_1240(runner, runner.new_state("hi", None), failed)
    completed = events[-1]
    assert isinstance(completed, CompletedEvent) and not completed.ok
    assert "unattended" not in (completed.usage or {})


@pytest.mark.parametrize(("mode", "label"), [(None, None), ("safe", "safe")])
def test_1529_exec_permission_mode_label(mode: str | None, label: str | None) -> None:
    """#1529: exec shows only Safe in the footer, so it seeds only Safe."""
    from untether.runners.run_options import EngineRunOptions, apply_run_options

    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    with apply_run_options(EngineRunOptions(permission_mode=mode)):
        assert runner.permission_mode_label() == label
