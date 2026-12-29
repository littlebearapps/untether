import re
from collections.abc import AsyncIterator
from typing import Any

import pytest

import untether.runner as runner_module
from untether.model import (
    ActionEvent,
    CompletedEvent,
    ResumeToken,
    StartedEvent,
    UntetherEvent,
)
from untether.runner import (
    _FOLDER_RUNS,
    CONTINUE_BUSY_TEXT,
    PRESPAWN_BLOCKED_KEY,
    RESUME_BUSY_TEXT,
    BaseRunner,
    JsonlRunState,
    JsonlSubprocessRunner,
    ResumeTokenMixin,
    _rc_label,
    _session_label,
    _stderr_excerpt,
)
from untether.utils.paths import reset_run_base_dir, set_run_base_dir


class _DummyRunner(ResumeTokenMixin, BaseRunner):
    engine = "dummy"
    resume_re = re.compile(r"(?im)^`?dummy resume (?P<token>[^`\s]+)`?$")

    async def run_impl(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[StartedEvent | CompletedEvent]:
        token = resume or ResumeToken(engine=self.engine, value="token")
        yield StartedEvent(engine=self.engine, resume=token, title="dummy")
        yield CompletedEvent(
            engine=self.engine,
            ok=True,
            answer=prompt,
            resume=token,
        )


class _DummyJsonlRunner(JsonlSubprocessRunner):
    engine = "dummy-jsonl"

    def command(self) -> str:
        return "dummy"

    def build_args(
        self,
        prompt: str,
        resume: ResumeToken | None,
        *,
        state: object,
    ) -> list[str]:
        _ = prompt, resume, state
        return []

    def translate(
        self,
        data: Any,
        *,
        state: Any,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
    ) -> list[UntetherEvent]:
        _ = data, state, resume, found_session
        return []


class _BareJsonlRunner(JsonlSubprocessRunner):
    engine = "bare-jsonl"


class _RunJsonlRunner(_DummyJsonlRunner):
    def stdin_payload(
        self,
        prompt: str,
        resume: ResumeToken | None,
        *,
        state: Any,
    ) -> bytes | None:
        _ = prompt, resume, state
        return None

    async def iter_json_lines(self, stream: Any) -> AsyncIterator[bytes]:
        _ = stream
        yield b'{"type": "started", "resume": "sid"}'
        yield b'{"type": "completed", "resume": "sid"}'

    def translate(
        self,
        data: Any,
        *,
        state: Any,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
    ) -> list[UntetherEvent]:
        _ = state, resume, found_session
        token_value = "sid"
        if isinstance(data, dict) and isinstance(data.get("resume"), str):
            token_value = data["resume"]
        token = ResumeToken(engine=self.engine, value=token_value)
        if isinstance(data, dict) and data.get("type") == "started":
            return [StartedEvent(engine=self.engine, resume=token, title="t")]
        if isinstance(data, dict) and data.get("type") == "completed":
            return [
                CompletedEvent(engine=self.engine, ok=True, answer="done", resume=token)
            ]
        return []


class _BranchingJsonlRunner(_DummyJsonlRunner):
    def stdin_payload(
        self,
        prompt: str,
        resume: ResumeToken | None,
        *,
        state: Any,
    ) -> bytes | None:
        _ = prompt, resume, state
        return None

    async def iter_json_lines(self, stream: Any) -> AsyncIterator[bytes]:
        _ = stream
        yield b"raise"
        yield b""
        yield b"invalid"
        yield b'{"type": "translate_error"}'
        yield b'{"type": "started", "resume": "sid"}'
        yield b'{"type": "started", "resume": "sid"}'
        yield b'{"type": "completed", "resume": "sid"}'
        yield b'{"type": "after"}'

    def decode_jsonl(self, *, line: bytes) -> Any | None:
        if line == b"raise":
            raise ValueError("boom")
        if line == b"invalid":
            return None
        return super().decode_jsonl(line=line)

    def translate(
        self,
        data: Any,
        *,
        state: Any,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
    ) -> list[UntetherEvent]:
        _ = state, resume, found_session
        if isinstance(data, dict) and data.get("type") == "translate_error":
            raise RuntimeError("nope")
        token_value = "sid"
        if isinstance(data, dict) and isinstance(data.get("resume"), str):
            token_value = data["resume"]
        token = ResumeToken(engine=self.engine, value=token_value)
        if isinstance(data, dict) and data.get("type") == "started":
            return [StartedEvent(engine=self.engine, resume=token, title="t")]
        if isinstance(data, dict) and data.get("type") == "completed":
            return [
                CompletedEvent(engine=self.engine, ok=True, answer="done", resume=token)
            ]
        return []


@pytest.mark.anyio
async def test_base_runner_run_locked_handles_resume() -> None:
    runner = _DummyRunner()
    events = [evt async for evt in runner.run("hello", None)]
    assert isinstance(events[0], StartedEvent)
    assert isinstance(events[-1], CompletedEvent)

    resume = ResumeToken(engine=runner.engine, value="resume")
    resumed = [evt async for evt in runner.run("again", resume)]
    assert isinstance(resumed[0], StartedEvent)
    assert resumed[0].resume == resume


@pytest.mark.anyio
async def test_base_runner_rejects_wrong_resume_engine() -> None:
    runner = _DummyRunner()
    bad_resume = ResumeToken(engine="other", value="oops")
    with pytest.raises(RuntimeError):
        _ = [evt async for evt in runner.run("hello", bad_resume)]


@pytest.mark.anyio
async def test_base_runner_run_impl_not_implemented() -> None:
    class _BareRunner(BaseRunner):
        engine = "bare"

    runner = _BareRunner()
    with pytest.raises(NotImplementedError):
        _ = [evt async for evt in runner.run_impl("hello", None)]


def test_resume_token_format_and_extract() -> None:
    runner = _DummyRunner()
    token = ResumeToken(engine=runner.engine, value="abc")
    assert runner.format_resume(token) == "`dummy resume abc`"
    assert runner.is_resume_line("`dummy resume abc`") is True
    text = "`dummy resume first`\n`dummy resume second`"
    assert runner.extract_resume(text) == ResumeToken(
        engine=runner.engine, value="second"
    )
    assert runner.extract_resume(None) is None

    with pytest.raises(RuntimeError):
        runner.format_resume(ResumeToken(engine="other", value="bad"))


def test_session_lock_reuse() -> None:
    runner = _DummyRunner()
    token = ResumeToken(engine=runner.engine, value="one")
    lock1 = runner.lock_for(token)
    lock2 = runner.lock_for(token)
    other = runner.lock_for(ResumeToken(engine=runner.engine, value="two"))
    assert lock1 is lock2
    assert other is not lock1


@pytest.mark.anyio
async def test_run_with_resume_lock_passthrough() -> None:
    runner = _DummyRunner()
    events = [
        evt async for evt in runner.run_with_resume_lock("hello", None, runner.run_impl)
    ]
    assert events


def test_jsonl_helpers() -> None:
    runner = _DummyJsonlRunner()
    state = JsonlRunState()

    note1 = runner.next_note_id(state)
    note2 = runner.next_note_id(state)
    assert note1.endswith(".1")
    assert note2.endswith(".2")

    event = runner.note_event("warn", state=state)
    assert isinstance(event, ActionEvent)
    assert event.action.detail == {}

    invalid = runner.invalid_json_events(raw="x", line="{}", state=state)
    invalid_event = invalid[0]
    assert isinstance(invalid_event, ActionEvent)
    assert invalid_event.action.detail["line"] == "{}"

    assert runner.decode_jsonl(line=b'{"a": 1}') == {"a": 1}
    assert runner.decode_jsonl(line=b"{") is None

    err_events = runner.decode_error_events(
        raw="oops", line="{}", error=ValueError("nope"), state=state
    )
    err_event = err_events[0]
    assert isinstance(err_event, ActionEvent)
    assert err_event.action.detail["error"] == "nope"

    translated = runner.translate_error_events(
        data={"type": "foo", "item": {"type": "bar"}},
        error=ValueError("boom"),
        state=state,
    )
    translated_event = translated[0]
    assert isinstance(translated_event, ActionEvent)
    detail = translated_event.action.detail
    assert detail["type"] == "foo"
    assert detail["item_type"] == "bar"

    resume = ResumeToken(engine=runner.engine, value="sid")
    processed = runner.process_error_events(
        2, resume=resume, found_session=None, state=state
    )
    processed_event = processed[-1]
    assert isinstance(processed_event, CompletedEvent)
    assert processed_event.ok is False
    assert processed_event.resume == resume

    stream_end = runner.stream_end_events(
        resume=None, found_session=resume, state=state
    )
    stream_event = stream_end[-1]
    assert isinstance(stream_event, CompletedEvent)
    assert stream_event.resume == resume

    started = StartedEvent(engine=runner.engine, resume=resume, title="t")
    found, emit = runner.handle_started_event(
        started, expected_session=None, found_session=None
    )
    assert found == resume
    assert emit is True

    found, emit = runner.handle_started_event(
        started, expected_session=None, found_session=resume
    )
    assert found == resume
    assert emit is False

    # #225: duplicate StartedEvents with meta (supplementary events used to
    # propagate late-arriving metadata like Pi's model from message_end)
    # must emit so note_event can merge the new meta into the footer.
    supplementary = StartedEvent(
        engine=runner.engine,
        resume=resume,
        title="t",
        meta={"model": "gpt-5.4"},
    )
    found, emit = runner.handle_started_event(
        supplementary, expected_session=None, found_session=resume
    )
    assert found == resume
    assert emit is True

    mismatch = StartedEvent(engine="other", resume=resume, title="t")
    with pytest.raises(RuntimeError):
        runner.handle_started_event(mismatch, expected_session=None, found_session=None)

    other_resume = ResumeToken(engine=runner.engine, value="other")
    with pytest.raises(RuntimeError):
        runner.handle_started_event(
            StartedEvent(engine=runner.engine, resume=other_resume, title="t"),
            expected_session=resume,
            found_session=None,
        )

    with pytest.raises(RuntimeError):
        runner.handle_started_event(
            StartedEvent(engine=runner.engine, resume=other_resume, title="t"),
            expected_session=None,
            found_session=resume,
        )


def test_next_note_id_requires_state_field() -> None:
    runner = _DummyJsonlRunner()
    with pytest.raises(RuntimeError):
        runner.next_note_id(object())


def test_jsonl_base_methods_raise_and_defaults() -> None:
    runner = _BareJsonlRunner()
    with pytest.raises(NotImplementedError):
        runner.command()
    with pytest.raises(NotImplementedError):
        runner.build_args("hi", None, state=None)
    with pytest.raises(NotImplementedError):
        runner.translate(data={}, state=None, resume=None, found_session=None)
    assert runner.pipes_error_message().startswith("bare-jsonl")
    state = runner.new_state("hi", None)
    assert isinstance(state, JsonlRunState)
    assert runner.start_run("hi", None, state=state) is None
    assert runner.env(state=state) is None
    assert runner.stdin_payload("hi", None, state=state) == b"hi"


@pytest.mark.anyio
async def test_jsonl_run_impl_smoke(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeProc:
        def __init__(self) -> None:
            self.stdout = object()
            self.stderr = object()
            self.stdin = None
            self.pid = 123

        async def wait(self) -> int:
            return 0

    class _FakeManager:
        def __init__(self, proc: _FakeProc) -> None:
            self._proc = proc

        async def __aenter__(self) -> _FakeProc:
            return self._proc

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

    proc = _FakeProc()

    def fake_manage_subprocess(*args: Any, **kwargs: Any) -> _FakeManager:
        _ = args, kwargs
        return _FakeManager(proc)

    async def fake_drain_stderr(*args: Any, **kwargs: Any) -> None:
        _ = args, kwargs
        return

    monkeypatch.setattr(runner_module, "manage_subprocess", fake_manage_subprocess)
    monkeypatch.setattr(runner_module, "drain_stderr", fake_drain_stderr)

    runner = _RunJsonlRunner()
    events = [evt async for evt in runner.run_impl("hello", None)]
    assert any(isinstance(evt, CompletedEvent) for evt in events)


@pytest.mark.anyio
async def test_runner_start_log_has_no_prompt_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#205: prompt content stays at DEBUG; INFO `runner.start` carries length only."""
    from structlog.testing import capture_logs

    class _FakeProc:
        def __init__(self) -> None:
            self.stdout = object()
            self.stderr = object()
            self.stdin = None
            self.pid = 999

        async def wait(self) -> int:
            return 0

    class _FakeManager:
        def __init__(self, proc: _FakeProc) -> None:
            self._proc = proc

        async def __aenter__(self) -> _FakeProc:
            return self._proc

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

    proc = _FakeProc()

    def fake_manage_subprocess(*args: Any, **kwargs: Any) -> _FakeManager:
        _ = args, kwargs
        return _FakeManager(proc)

    async def fake_drain_stderr(*args: Any, **kwargs: Any) -> None:
        _ = args, kwargs
        return

    monkeypatch.setattr(runner_module, "manage_subprocess", fake_manage_subprocess)
    monkeypatch.setattr(runner_module, "drain_stderr", fake_drain_stderr)

    runner = _RunJsonlRunner()
    secret_prompt = "API_KEY=sk-abc1234567890ABCDEFGH and run my task"
    with capture_logs() as logs:
        _ = [evt async for evt in runner.run_impl(secret_prompt, None)]

    start_events = [r for r in logs if r.get("event") == "runner.start"]
    assert start_events, "runner.start event must fire"
    for record in start_events:
        # Prompt content must NOT appear in the INFO log under any key.
        assert "prompt" not in record
        assert "prompt_preview" not in record
        # But length should be there for ops visibility.
        assert record.get("prompt_len") == len(secret_prompt)
        assert "API_KEY" not in str(record)


@pytest.mark.anyio
@pytest.mark.parametrize("prompt", ["my number is 0400 000 000", "-x 0400 000 000"])
@pytest.mark.parametrize("form", ["{}", "--prompt={}"])
async def test_1782_prompt_in_argv_stays_out_of_the_info_log(
    prompt: str, form: str
) -> None:
    from structlog.testing import capture_logs

    class _ArgvPromptRunner(_RunJsonlRunner):
        def command(self) -> str:
            return "true"

        def build_args(self, prompt: str, resume: Any, *, state: Any) -> list[str]:
            _ = resume, state
            return ["--mode", "json", form.format(self.sanitize_prompt(prompt))]

    with capture_logs() as logs:
        _ = [evt async for evt in _ArgvPromptRunner().run_impl(prompt, None)]

    by_name = {r["event"]: r for r in logs if r["log_level"] != "debug"}
    for name in ("runner.start", "subprocess.spawn"):
        args = by_name[name]["args"]
        assert args[:2] == ["--mode", "json"]
        assert args[2].endswith("<prompt redacted>")
    assert "0400" not in str(list(by_name.values()))


@pytest.mark.anyio
async def test_jsonl_run_impl_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeProc:
        def __init__(self) -> None:
            self.stdout = object()
            self.stderr = object()
            self.stdin = None
            self.pid = 456

        async def wait(self) -> int:
            return 0

    class _FakeManager:
        def __init__(self, proc: _FakeProc) -> None:
            self._proc = proc

        async def __aenter__(self) -> _FakeProc:
            return self._proc

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

    proc = _FakeProc()

    def fake_manage_subprocess(*args: Any, **kwargs: Any) -> _FakeManager:
        _ = args, kwargs
        return _FakeManager(proc)

    async def fake_drain_stderr(*args: Any, **kwargs: Any) -> None:
        _ = args, kwargs
        return

    monkeypatch.setattr(runner_module, "manage_subprocess", fake_manage_subprocess)
    monkeypatch.setattr(runner_module, "drain_stderr", fake_drain_stderr)

    runner = _BranchingJsonlRunner()
    events = [evt async for evt in runner.run_impl("hello", None)]
    assert any(isinstance(evt, CompletedEvent) for evt in events)


# ===========================================================================
# Error formatting helpers
# ===========================================================================


def test_rc_label_positive() -> None:
    assert _rc_label(1) == "rc=1"
    assert _rc_label(127) == "rc=127"


def test_rc_label_negative_signal() -> None:
    label = _rc_label(-15)
    assert "rc=-15" in label
    assert "SIGTERM" in label


def test_rc_label_negative_unknown() -> None:
    label = _rc_label(-999)
    assert "rc=-999" in label


def test_session_label_with_found_session() -> None:
    token = ResumeToken(engine="test", value="abcdef1234567890")
    label = _session_label(token, None)
    assert label is not None
    assert "abcdef12" in label
    assert "new" in label


def test_session_label_resumed() -> None:
    token = ResumeToken(engine="test", value="abcdef1234567890")
    label = _session_label(token, token)
    assert label is not None
    assert "resumed" in label


def test_session_label_none() -> None:
    assert _session_label(None, None) is None


def test_stderr_excerpt_none() -> None:
    assert _stderr_excerpt(None) is None
    assert _stderr_excerpt([]) is None


def test_stderr_excerpt_short() -> None:
    result = _stderr_excerpt(["line 1", "line 2"])
    assert result == "line 1\nline 2"


def test_stderr_excerpt_truncates() -> None:
    long_lines = ["x" * 200, "y" * 200]
    result = _stderr_excerpt(long_lines, max_chars=300)
    assert result is not None
    assert len(result) == 301  # 300 + ellipsis char
    assert result.endswith("…")


def test_process_error_events_enriched_message() -> None:
    """process_error_events includes rc label, session, and stderr."""
    runner = _DummyJsonlRunner()
    state = JsonlRunState()
    token = ResumeToken(engine=runner.engine, value="abc12345deadbeef")
    events = runner.process_error_events(
        -15,
        resume=token,
        found_session=token,
        state=state,
        stderr_lines=["some error output"],
    )
    completed = events[-1]
    assert isinstance(completed, CompletedEvent)
    assert completed.error is not None
    assert "SIGTERM" in completed.error
    assert "abc12345" in completed.error
    assert "some error output" in completed.error


def test_stream_end_events_enriched_message() -> None:
    """stream_end_events includes session info."""
    runner = _DummyJsonlRunner()
    state = JsonlRunState()
    token = ResumeToken(engine=runner.engine, value="abc12345deadbeef")
    events = runner.stream_end_events(
        resume=token,
        found_session=token,
        state=state,
    )
    completed = events[-1]
    assert isinstance(completed, CompletedEvent)
    assert completed.error is not None
    assert "abc12345" in completed.error
    assert "resumed" in completed.error


@pytest.mark.anyio
async def test_drain_stderr_capture() -> None:
    """drain_stderr collects lines into capture list."""
    import anyio

    from untether.utils.streams import _STDERR_CAPTURE_MAX, drain_stderr

    send, receive = anyio.create_memory_object_stream[bytes](32)
    capture: list[str] = []

    async with anyio.create_task_group() as tg:

        async def _write() -> None:
            async with send:
                for i in range(_STDERR_CAPTURE_MAX + 5):
                    await send.send(f"line {i}\n".encode())

        tg.start_soon(_write)
        await drain_stderr(
            receive,
            __import__("structlog").get_logger(),
            "test",
            capture,  # type: ignore[arg-type]
        )

    assert len(capture) == _STDERR_CAPTURE_MAX
    assert capture[0] == "line 0"


@pytest.mark.anyio
async def test_drain_stderr_no_capture() -> None:
    """drain_stderr works without capture param."""
    import anyio

    from untether.utils.streams import drain_stderr

    send, receive = anyio.create_memory_object_stream[bytes](8)

    async with anyio.create_task_group() as tg:

        async def _write() -> None:
            async with send:
                await send.send(b"hello\n")

        tg.start_soon(_write)
        await drain_stderr(receive, __import__("structlog").get_logger(), "test")  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_drain_stderr_on_line_called_per_line() -> None:
    """#558 phase 03: the opt-in hook sees every line, past the capture cap."""
    import anyio

    from untether.utils.streams import _STDERR_CAPTURE_MAX, drain_stderr

    send, receive = anyio.create_memory_object_stream[bytes](64)
    seen: list[str] = []
    capture: list[str] = []
    total = _STDERR_CAPTURE_MAX + 5

    async with anyio.create_task_group() as tg:

        async def _write() -> None:
            async with send:
                for i in range(total):
                    await send.send(f"line {i}\n".encode())

        tg.start_soon(_write)
        await drain_stderr(
            receive,  # type: ignore[arg-type]
            __import__("structlog").get_logger(),
            "test",
            capture,
            on_line=seen.append,
        )

    assert seen == [f"line {i}" for i in range(total)]
    assert len(capture) == _STDERR_CAPTURE_MAX


@pytest.mark.anyio
async def test_drain_stderr_on_line_exception_does_not_break_drain() -> None:
    import anyio
    from structlog.testing import capture_logs

    from untether.utils.streams import drain_stderr

    send, receive = anyio.create_memory_object_stream[bytes](8)
    capture: list[str] = []

    def _boom(line: str) -> None:
        raise ValueError(f"hook failed on {line}")

    with capture_logs() as logs:
        async with anyio.create_task_group() as tg:

            async def _write() -> None:
                async with send:
                    await send.send(b"one\n")
                    await send.send(b"two\n")

            tg.start_soon(_write)
            await drain_stderr(
                receive,  # type: ignore[arg-type]
                __import__("structlog").get_logger(),
                "test",
                capture,
                on_line=_boom,
            )

    assert capture == ["one", "two"]
    hook_errors = [e for e in logs if e["event"] == "subprocess.stderr.hook_error"]
    assert len(hook_errors) == 2


def _record_drain_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, Any]]:
    calls: list[tuple[Any, Any]] = []

    class _FakeProc:
        def __init__(self) -> None:
            self.stdout = object()
            self.stderr = object()
            self.stdin = None
            self.pid = 4242
            self.returncode = 0

        async def wait(self) -> int:
            return 0

    class _FakeManager:
        async def __aenter__(self) -> _FakeProc:
            return _FakeProc()

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

    async def fake_drain_stderr(*args: Any, **kwargs: Any) -> None:
        calls.append((args, kwargs))

    monkeypatch.setattr(
        runner_module, "manage_subprocess", lambda *a, **k: _FakeManager()
    )
    monkeypatch.setattr(runner_module, "drain_stderr", fake_drain_stderr)
    return calls


@pytest.mark.anyio
async def test_base_run_impl_passes_no_hook_when_not_overridden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Engines that don't override ``on_stderr_line`` drain byte-identically:
    the same four positional args, no keyword."""
    calls = _record_drain_calls(monkeypatch)
    events = [evt async for evt in _RunJsonlRunner().run_impl("hello", None)]
    assert any(isinstance(evt, CompletedEvent) for evt in events)
    ((args, kwargs),) = calls
    assert len(args) == 4 and kwargs == {}


@pytest.mark.anyio
async def test_base_run_impl_passes_hook_when_overridden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    class _Hooked(_RunJsonlRunner):
        def on_stderr_line(self, line: str, *, state: Any, proc: Any) -> None:
            seen.append(line)

    calls = _record_drain_calls(monkeypatch)
    events = [evt async for evt in _Hooked().run_impl("hello", None)]
    assert any(isinstance(evt, CompletedEvent) for evt in events)
    ((args, kwargs),) = calls
    assert len(args) == 4 and set(kwargs) == {"on_line"}
    kwargs["on_line"]("hello stderr")
    assert seen == ["hello stderr"]


def test_only_antigravity_codex_and_opencode_override_the_stderr_hook() -> None:
    """Pi (and the deprecated engines) keep the base no-op, so their stderr drain
    is unchanged (#558 phase 03, REVIEW M2). Codex reads its untrusted-project
    warning there (#1240); OpenCode reads its auto-rejected permission (#1384)."""
    from untether.runners.antigravity import AntigravityRunner
    from untether.runners.codex import CodexRunner
    from untether.runners.opencode import OpenCodeRunner
    from untether.runners.pi import PiRunner

    base = JsonlSubprocessRunner.on_stderr_line
    assert PiRunner.on_stderr_line is base
    for cls in (AntigravityRunner, CodexRunner, OpenCodeRunner):
        assert cls.on_stderr_line is not base, cls


@pytest.mark.anyio
async def test_kill_with_escalation_sigkills_a_sigterm_proof_process() -> None:
    import sys
    import time

    import anyio

    from untether.runner import _STDERR_HOOK_TG

    script = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('ready', flush=True); time.sleep(60)"
    )
    proc = await anyio.open_process(
        [sys.executable, "-c", script], start_new_session=True
    )
    try:
        assert proc.stdout is not None
        await proc.stdout.receive()  # SIGTERM handler installed
        runner = _RunJsonlRunner()
        runner._KILL_ESCALATION_S = 0.5
        start = time.monotonic()
        async with anyio.create_task_group() as tg:
            token = _STDERR_HOOK_TG.set(tg)
            try:
                runner.kill_with_escalation(proc)
            finally:
                _STDERR_HOOK_TG.reset(token)
        rc = await proc.wait()
        assert rc == -9
        assert 0.4 <= time.monotonic() - start < 5
    finally:
        if proc.returncode is None:
            proc.kill()
        await proc.aclose()


# ===========================================================================
# Signal error hints
# ===========================================================================


class TestSignalErrorHints:
    """get_error_hint returns actionable hints for signal-based errors."""

    def test_sigterm_hint(self) -> None:
        from untether.error_hints import get_error_hint

        hint = get_error_hint("dummy-jsonl failed (rc=-15 (SIGTERM)).")
        assert hint is not None
        assert "restarted" in hint.lower()
        assert "resume" in hint.lower()

    def test_sigkill_hint(self) -> None:
        from untether.error_hints import get_error_hint

        hint = get_error_hint("dummy-jsonl failed (rc=-9 (SIGKILL)).")
        assert hint is not None
        assert "terminated" in hint.lower()

    def test_sigabrt_hint(self) -> None:
        from untether.error_hints import get_error_hint

        hint = get_error_hint("dummy-jsonl failed (rc=-6 (SIGABRT)).")
        assert hint is not None
        assert "aborted" in hint.lower()

    def test_signal_hint_case_insensitive(self) -> None:
        from untether.error_hints import get_error_hint

        hint = get_error_hint("process received sigterm unexpectedly")
        assert hint is not None

    def test_no_hint_for_normal_exit(self) -> None:
        from untether.error_hints import CLI_EXIT_HINT, get_error_hint

        # #1439: no signal hint, just the generic CLI-exit one.
        hint = get_error_hint("dummy-jsonl failed (rc=1).")
        assert hint == CLI_EXIT_HINT


# ===========================================================================
# Phase 2g: Stderr sanitisation (#85)
# ===========================================================================


class TestStderrSanitisation:
    """_sanitise_stderr redacts URLs, then absolute paths."""

    def test_redacts_absolute_path(self) -> None:
        from untether.runner import _sanitise_stderr

        result = _sanitise_stderr("Error at /home/user/project/src/main.py:42")
        assert "/home/user" not in result
        assert "[path]" in result

    def test_redacts_url(self) -> None:
        from untether.runner import _sanitise_stderr

        result = _sanitise_stderr("See https://api.example.com/v2/status for details")
        assert result == "See [url] for details"

    def test_preserves_normal_text(self) -> None:
        from untether.runner import _sanitise_stderr

        text = "Error: connection refused on port 8080"
        result = _sanitise_stderr(text)
        assert result == text

    def test_redacts_multiple_paths_and_urls(self) -> None:
        from untether.runner import _sanitise_stderr

        text = (
            "Error in /usr/local/lib/python/module.py: See http://docs.example.com/help"
        )
        result = _sanitise_stderr(text)
        assert "/usr/local" not in result
        assert "docs.example.com" not in result
        assert result.count("[path]") >= 1

    def test_stderr_excerpt_applies_sanitisation(self) -> None:
        result = _stderr_excerpt(["/home/user/.config/secret.json: not found"])
        assert result is not None
        assert "/home/user" not in result
        assert "[path]" in result

    def test_redacts_macos_user_path(self) -> None:
        # #208: macOS uses /Users/<user>/...
        from untether.runner import _sanitise_stderr

        result = _sanitise_stderr("Error at /Users/alice/Library/foo.log:42")
        assert "/Users/alice" not in result
        assert "[path]" in result
        assert ":42" in result  # line marker survives

    def test_redacts_macos_private_var(self) -> None:
        # #208: macOS temp lives under /private/var/folders/...
        from untether.runner import _sanitise_stderr

        result = _sanitise_stderr("/private/var/folders/abc/T/run.log: not found")
        assert "/private/var" not in result
        assert "[path]" in result

    def test_redacts_tmp_path(self) -> None:
        from untether.runner import _sanitise_stderr

        result = _sanitise_stderr("Failed to open /tmp/run-xyz.lock")
        assert "/tmp" not in result
        assert "[path]" in result

    def test_redacts_var_log_path(self) -> None:
        from untether.runner import _sanitise_stderr

        result = _sanitise_stderr("See /var/log/journal/system.log for details")
        assert "/var/log" not in result
        assert "[path]" in result

    def test_redacts_container_workspace_path(self) -> None:
        # #208: container conventions (/app, /workspace).
        from untether.runner import _sanitise_stderr

        result = _sanitise_stderr("Crash in /app/main.py and /workspace/src/lib.py")
        assert "/app/main.py" not in result
        assert "/workspace" not in result
        assert result.count("[path]") >= 2

    def test_redacts_root_home(self) -> None:
        from untether.runner import _sanitise_stderr

        result = _sanitise_stderr("Permission denied at /root/.ssh/id_rsa")
        assert "/root" not in result
        assert "[path]" in result

    def test_redacts_etc_path(self) -> None:
        from untether.runner import _sanitise_stderr

        result = _sanitise_stderr("Could not parse /etc/untether/config.toml")
        assert "/etc/untether" not in result
        assert "[path]" in result

    def test_preserves_short_root_segments(self) -> None:
        # Sanity: bare `/x` or `/y` (no segment) must NOT trigger [path].
        from untether.runner import _sanitise_stderr

        text = "Use option /x to enable verbose mode"
        assert _sanitise_stderr(text) == text

    # #1033: paths used to be redacted before URLs, so the generic path
    # pattern ate ``//host/path`` and left ``https:[path]?token=…`` behind.
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            pytest.param(
                "GET https://api.example.com/v1/items?token=S3CRET&sig=S3CRET failed",
                "GET [url] failed",
                id="query-string",
            ),
            pytest.param(
                "Open https://accounts.example.com/o/oauth2/auth?code=S3CRET"
                "&state=S3CRET#frag to sign in",
                "Open [url] to sign in",
                id="oauth-callback",
            ),
            pytest.param(
                "fatal: unable to access "
                "'https://bob:S3CRET@git.example.com/org/repo.git/': 403",
                "fatal: unable to access '[url]': 403",
                id="userinfo",
            ),
            pytest.param(
                "wrote /home/user/proj/out.log after POST "
                "https://hooks.example.com/services/T0/B0?key=S3CRET (500)",
                "wrote [path] after POST [url] (500)",
                id="url-beside-path",
            ),
            pytest.param(
                "dial WSS://stream.example.com/v2/socket?access_token=S3CRET",
                "dial [url]",
                id="other-scheme-upper-case",
            ),
            pytest.param(
                "see https://example.com?api_key=S3CRET",
                "see [url]",
                id="query-without-path",
            ),
            pytest.param(
                "Error at /home/user/project/src/main.py:42",
                "Error at [path]:42",
                id="plain-path-unchanged",
            ),
        ],
    )
    def test_redacts_whole_urls_before_paths(self, text: str, expected: str) -> None:
        from untether.runner import _sanitise_stderr

        result = _sanitise_stderr(text)
        assert result == expected
        assert "S3CRET" not in result
        assert "example.com" not in result

    def test_stderr_excerpt_redacts_url_query_string(self) -> None:
        # #1033: the excerpt every runner puts on an error card.
        result = _stderr_excerpt(
            ["Error: POST https://api.example.com/v1/auth?token=S3CRET returned 401"]
        )
        assert result == "Error: POST [url] returned 401"


class _GatedContinueRunner(ResumeTokenMixin, BaseRunner):
    """Resolves a /continue token to ``continue_resolves_to`` and blocks on a gate."""

    engine = "dummy"
    resume_re = re.compile(r"(?im)^`?dummy resume (?P<token>[^`\s]+)`?$")

    def __init__(self) -> None:
        self.gate = None
        self.started: list[str] = []
        self.continue_resolves_to: list[str] = []

    async def run_impl(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[StartedEvent | CompletedEvent]:
        if resume is not None and resume.is_continue:
            token = ResumeToken(
                engine=self.engine, value=self.continue_resolves_to.pop(0)
            )
        else:
            token = resume or ResumeToken(engine=self.engine, value="fresh")
        yield StartedEvent(engine=self.engine, resume=token, title="dummy")
        self.started.append(prompt)
        await self.gate.wait()
        yield CompletedEvent(engine=self.engine, ok=True, answer=prompt, resume=token)


async def _drain(runner: BaseRunner, prompt: str, resume: ResumeToken | None) -> None:
    async for _ in runner.run(prompt, resume):
        pass


@pytest.mark.anyio
async def test_817_concurrent_continue_runs_do_not_share_a_lock(tmp_path) -> None:
    import anyio

    runner = _GatedContinueRunner()
    runner.gate = anyio.Event()
    runner.continue_resolves_to = ["sess-a", "sess-b"]
    cont = ResumeToken(engine=runner.engine, value="", is_continue=True)
    async with anyio.create_task_group() as tg:
        # In two projects: in one, the second is refused (#1931).
        for name in ("first", "second"):
            token = set_run_base_dir(tmp_path / name)
            tg.start_soon(_drain, runner, name, cont)
            reset_run_base_dir(token)
        with anyio.fail_after(2):
            while len(runner.started) < 2:
                await anyio.sleep(0.01)
        # Both /continue runs are inside run_impl at once: no shared "dummy:" lock.
        assert sorted(runner.started) == ["first", "second"]
        assert runner.lock_for(ResumeToken(engine="dummy", value="")).value == 1
        runner.gate.set()


_CONTINUE = ResumeToken(engine="dummy", value="", is_continue=True)


class _BusyFolderRunner(_GatedContinueRunner):
    """Holds a /continue's session name back until ``named`` is set."""

    named: Any = None

    async def run_impl(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[StartedEvent | CompletedEvent]:
        self.started.append(prompt)  # the process has the prompt
        if resume is not None and resume.is_continue:
            await self.named.wait()
            resume = ResumeToken(engine=self.engine, value="sess-a")
        token = resume or ResumeToken(engine=self.engine, value="fresh")
        yield StartedEvent(engine=self.engine, resume=token, title="dummy")
        await self.gate.wait()
        yield CompletedEvent(engine=self.engine, ok=True, answer=prompt, resume=token)


async def _refused(runner: BaseRunner, token: ResumeToken = _CONTINUE) -> Any:
    import anyio

    with anyio.fail_after(2):
        (event,) = [e async for e in runner.run("again", token)]
    return event


async def _until(condition: Any) -> None:
    import anyio

    with anyio.fail_after(2):
        while not condition():
            await anyio.sleep(0.01)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "first", [None, ResumeToken(engine="dummy", value="sess-a"), _CONTINUE]
)
async def test_1931_continue_is_refused_while_a_run_works_in_the_folder(
    tmp_path, first: ResumeToken | None
) -> None:
    """The runner is shared by all chats, so this covers a second chat or topic
    on the same project too. Another project isn't held up."""
    import anyio

    runner = _BusyFolderRunner()
    runner.gate, runner.named = anyio.Event(), anyio.Event()
    runner.named.set()
    (tmp_path / "a").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "a")
    async with anyio.create_task_group() as tg:
        token = set_run_base_dir(tmp_path / "a")
        tg.start_soon(_drain, runner, "work", first)
        reset_run_base_dir(token)
        await _until(lambda: runner.started == ["work"])
        for folder in ("a", "link"):
            token = set_run_base_dir(tmp_path / folder)
            event = await _refused(runner)
            reset_run_base_dir(token)
            assert isinstance(event, CompletedEvent)
            assert event.error == CONTINUE_BUSY_TEXT and event.ok is False
            assert event.usage == {PRESPAWN_BLOCKED_KEY: "continue_busy"}
        token = set_run_base_dir(tmp_path / "b")
        tg.start_soon(_drain, runner, "elsewhere", _CONTINUE)
        reset_run_base_dir(token)
        await _until(lambda: "elsewhere" in runner.started)
        assert "again" not in runner.started
        runner.gate.set()
    token = set_run_base_dir(tmp_path / "a")
    await _drain(runner, "after", _CONTINUE)
    reset_run_base_dir(token)
    assert runner.started[-1] == "after"
    assert not _FOLDER_RUNS


@pytest.mark.anyio
@pytest.mark.parametrize("engine", ["pi", "opencode", "codex", "codex-app-server"])
async def test_1931_every_engine_goes_through_the_check(engine, monkeypatch) -> None:
    import anyio

    from untether.runners.codex import CodexRunner
    from untether.runners.codex_app_server import CodexAppServerRunner
    from untether.runners.opencode import OpenCodeRunner
    from untether.runners.pi import PiRunner

    runner: Any = {
        "pi": lambda: PiRunner(extra_args=[], model=None, provider=None),
        "opencode": OpenCodeRunner,
        "codex": lambda: CodexRunner(codex_cmd="codex", extra_args=[]),
        "codex-app-server": lambda: CodexAppServerRunner(
            codex_cmd="codex", extra_args=[]
        ),
    }[engine]()
    gate = anyio.Event()
    started: list[str] = []

    async def run_impl(self: Any, prompt: str, resume: ResumeToken | None) -> Any:
        started.append(prompt)
        await gate.wait()
        yield CompletedEvent(engine=self.engine, ok=True, answer="", resume=None)

    monkeypatch.setattr(type(runner), "run_impl", run_impl)
    cont = ResumeToken(engine=runner.engine, value="", is_continue=True)
    async with anyio.create_task_group() as tg:
        tg.start_soon(_drain, runner, "work", None)
        await _until(lambda: started == ["work"])
        event = await _refused(runner, cont)
        assert event.error == CONTINUE_BUSY_TEXT
        gate.set()
    assert started == ["work"]


@pytest.mark.anyio
async def test_1931_continue_waits_for_an_answered_run_to_exit(monkeypatch) -> None:
    import anyio

    runner = _BusyFolderRunner()
    runner.gate, runner.named = anyio.Event(), anyio.Event()
    runner.gate.set()
    runner.named.set()
    events = runner.run("first", None)
    async for event in events:
        if isinstance(event, CompletedEvent):
            break  # answered, its process still there
    async with anyio.create_task_group() as tg:
        tg.start_soon(_drain, runner, "again", _CONTINUE)
        await anyio.sleep(0.15)
        assert runner.started == ["first"]
        await events.aclose()
    assert runner.started == ["first", "again"]

    # It never exits: refused, not run beside it.
    monkeypatch.setattr("untether.runner._CONTINUE_EXIT_WAIT_S", 0.1)
    events = runner.run("lingers", None)
    async for event in events:
        if isinstance(event, CompletedEvent):
            break
    event = await _refused(runner)
    assert event.error == CONTINUE_BUSY_TEXT
    await events.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("own_check", [False, True])
async def test_1931_message_right_after_continue_waits_for_its_session(
    own_check: bool, monkeypatch
) -> None:
    """The mirror image: the chat's saved session may be the very one the
    /continue is about to open. For Claude and Antigravity too."""
    import anyio

    monkeypatch.setattr(_BusyFolderRunner, "_OWN_CONTINUE_CHECK", own_check)
    runner = _BusyFolderRunner()
    runner.gate, runner.named = anyio.Event(), anyio.Event()
    async with anyio.create_task_group() as tg:
        tg.start_soon(_drain, runner, "continue", _CONTINUE)
        await _until(lambda: runner.started == ["continue"])
        same, other = (ResumeToken(engine="dummy", value=v) for v in ("sess-a", "b"))
        tg.start_soon(_drain, runner, "same", same)
        tg.start_soon(_drain, runner, "other", other)
        tg.start_soon(_drain, runner, "new", None)
        await _until(lambda: "new" in runner.started)
        assert runner.started == ["continue", "new"]
        runner.named.set()
        await _until(lambda: "other" in runner.started)
        assert "same" not in runner.started  # queued behind the session's lock
        runner.gate.set()
    assert runner.started[-1] == "same"


@pytest.mark.anyio
async def test_1931_message_is_refused_while_a_continue_is_stuck(monkeypatch) -> None:
    """The /continue has its prompt but hasn't named its session for long: it may
    be this very one, so a second process never starts on it."""
    import anyio

    monkeypatch.setattr("untether.runner._CONTINUE_NAME_WAIT_S", 0.1)
    runner = _BusyFolderRunner()
    runner.gate, runner.named = anyio.Event(), anyio.Event()
    runner.gate.set()
    same = ResumeToken(engine="dummy", value="sess-a")
    async with anyio.create_task_group() as tg:
        tg.start_soon(_drain, runner, "stuck", _CONTINUE)
        await _until(lambda: runner.started == ["stuck"])
        event = await _refused(runner, same)
        assert event.error == RESUME_BUSY_TEXT and event.ok is False
        assert event.usage == {PRESPAWN_BLOCKED_KEY: "continue_busy"}
        assert event.resume == same  # the chat keeps its session
        with anyio.fail_after(2):
            await _drain(runner, "new", None)  # no saved session, no clash
        assert runner.started == ["stuck", "new"]
        runner.named.set()
    await _drain(runner, "again", same)
    assert runner.started[-1] == "again"
    assert not _FOLDER_RUNS


@pytest.mark.anyio
async def test_1931_a_continue_that_knows_its_session_holds_no_other_up() -> None:
    """Claude and Antigravity lock the session before the spawn, so only a
    message for that one waits, however long the start takes."""
    import anyio

    class _Claims(_BusyFolderRunner):
        _OWN_CONTINUE_CHECK = True

        async def run_impl(
            self, prompt: str, resume: ResumeToken | None
        ) -> AsyncIterator[StartedEvent | CompletedEvent]:
            if resume is not None and resume.is_continue:
                assert self.claim_session(ResumeToken(engine="dummy", value="sess-a"))
            async for event in super().run_impl(prompt, resume):
                yield event

    runner = _Claims()
    runner.gate, runner.named = anyio.Event(), anyio.Event()
    async with anyio.create_task_group() as tg:
        tg.start_soon(_drain, runner, "continue", _CONTINUE)
        await _until(lambda: runner.started == ["continue"])
        for value in ("sess-a", "b"):
            token = ResumeToken(engine="dummy", value=value)
            tg.start_soon(_drain, runner, value, token)
        await _until(lambda: runner.started == ["continue", "b"])
        await anyio.sleep(0.1)
        assert "sess-a" not in runner.started
        runner.named.set()
        runner.gate.set()
    assert runner.started[-1] == "sess-a"


@pytest.mark.anyio
async def test_817_continue_run_locks_its_real_session_id() -> None:
    import anyio

    runner = _GatedContinueRunner()
    runner.gate = anyio.Event()
    runner.continue_resolves_to = ["sess-a"]
    cont = ResumeToken(engine=runner.engine, value="", is_continue=True)
    async with anyio.create_task_group() as tg:
        tg.start_soon(_drain, runner, "continue", cont)
        with anyio.fail_after(2):
            while runner.started != ["continue"]:
                await anyio.sleep(0.01)
        # The real session id is locked, so a normal resume of it must wait.
        assert runner.lock_for(ResumeToken(engine="dummy", value="sess-a")).value == 0
        tg.start_soon(
            _drain, runner, "resume", ResumeToken(engine="dummy", value="sess-a")
        )
        await anyio.sleep(0.1)
        assert runner.started == ["continue"]
        runner.gate.set()
    assert runner.started == ["continue", "resume"]


@pytest.mark.anyio
async def test_817_continue_token_for_other_engine_is_rejected() -> None:
    runner = _GatedContinueRunner()
    bad = ResumeToken(engine="other", value="", is_continue=True)
    with pytest.raises(RuntimeError):
        await _drain(runner, "x", bad)


class _TaskGroupRunner(ResumeTokenMixin, BaseRunner):
    """``run_impl`` yields from inside an anyio task group, like Claude's."""

    engine = "dummy"
    resume_re = re.compile(r"(?im)^`?dummy resume (?P<token>[^`\s]+)`?$")

    def __init__(self) -> None:
        self.closed_in_task: object | None = None

    async def run_impl(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[StartedEvent | CompletedEvent]:
        import anyio

        token = resume or ResumeToken(engine=self.engine, value="tg")
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(anyio.sleep_forever)
                yield StartedEvent(engine=self.engine, resume=token, title="dummy")
                yield CompletedEvent(
                    engine=self.engine, ok=True, answer=prompt, resume=token
                )
                tg.cancel_scope.cancel()
        finally:
            self.closed_in_task = anyio.get_current_task().id


@pytest.mark.anyio
@pytest.mark.parametrize("resume_value", [None, "sess-1"])
async def test_closing_run_closes_run_impl_in_the_same_task(
    resume_value: str | None,
) -> None:
    """rc15 integration finding: the consumer is cancelled while blocked in its
    own body (a stalled Telegram send), then closes ``runner.run()`` as
    runner_bridge's #614 ``finally`` does. The inner ``run_impl`` must be closed
    in that task too, not left for the event loop to finalise elsewhere, which
    raised "Attempted to exit cancel scope in a different task"."""
    import anyio

    from untether.runner_bridge import _close_runner_events

    runner = _TaskGroupRunner()
    resume = (
        ResumeToken(engine=runner.engine, value=resume_value) if resume_value else None
    )
    consumer_task: list[object] = []
    blocked = anyio.Event()

    async def consume() -> None:
        consumer_task.append(anyio.get_current_task().id)
        events = runner.run("go", resume)
        try:
            async for _evt in events:
                blocked.set()
                await anyio.sleep_forever()  # stuck outside the generator
        finally:
            await _close_runner_events(events)

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            tg.start_soon(consume)
            await blocked.wait()
            tg.cancel_scope.cancel()

    assert runner.closed_in_task == consumer_task[0]


@pytest.mark.anyio
async def test_1120_trigger_run_env_carries_run_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1120: a cron/webhook run's child env has UNTETHER_TRIGGER and
    UNTETHER_RUN_ID; an engine that inherits the service env (env() is
    None) still gets them."""
    from untether.context import RunContext
    from untether.utils.paths import reset_run_context, set_run_context

    seen: dict[str, Any] = {}

    class _Stop(Exception):
        pass

    def fake_manage_subprocess(*args: Any, **kwargs: Any) -> Any:
        seen["env"] = kwargs.get("env")
        raise _Stop

    monkeypatch.setattr(runner_module, "manage_subprocess", fake_manage_subprocess)
    monkeypatch.delenv("UNTETHER_RUN_ID", raising=False)

    token = set_run_context(RunContext(trigger_source="webhook:gh", run_id="rid-9"))
    try:
        with pytest.raises(_Stop):
            _ = [evt async for evt in _RunJsonlRunner().run_impl("hi", None)]
    finally:
        reset_run_context(token)
    assert seen["env"]["UNTETHER_TRIGGER"] == "webhook:gh"
    assert seen["env"]["UNTETHER_RUN_ID"] == "rid-9"
