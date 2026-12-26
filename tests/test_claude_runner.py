import contextlib
import json
import signal
import time
import types
from datetime import UTC
from pathlib import Path
from typing import cast

import anyio
import pytest
import structlog

import untether.runners.claude as claude_runner
from untether.model import ActionEvent, CompletedEvent, ResumeToken, StartedEvent
from untether.runners.claude import (
    ENGINE,
    ClaudeRunner,
    ClaudeStreamState,
    has_live_background_work,
    translate_claude_event,
)
from untether.schemas import claude as claude_schema


def _load_fixture(
    name: str, *, session_id: str | None = None
) -> list[claude_schema.StreamJsonMessage]:
    path = Path(__file__).parent / "fixtures" / name
    events = [
        claude_schema.decode_stream_json_line(line)
        for line in path.read_bytes().splitlines()
        if line.strip()
    ]
    if session_id is None:
        return events
    return [
        event for event in events if getattr(event, "session_id", None) == session_id
    ]


def _decode_event(payload: dict) -> claude_schema.StreamJsonMessage:
    data_payload = dict(payload)
    data_payload.setdefault("uuid", "uuid")
    data_payload.setdefault("session_id", "session")
    match data_payload.get("type"):
        case "assistant":
            message = dict(data_payload.get("message", {}))
            message.setdefault("role", "assistant")
            message.setdefault("content", [])
            message.setdefault("model", "claude")
            data_payload["message"] = message
        case "user":
            message = dict(data_payload.get("message", {}))
            message.setdefault("role", "user")
            message.setdefault("content", [])
            data_payload["message"] = message
    data = json.dumps(data_payload).encode("utf-8")
    return claude_schema.decode_stream_json_line(data)


# ---------------------------------------------------------------------------
# #350 — pre-spawn RAM guard on the shared JsonlSubprocessRunner base class
# ---------------------------------------------------------------------------


def test_prespawn_ram_guard_blocks_when_below_threshold(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """When MemAvailable < block_mb, _check_prespawn_ram_guard returns a
    CompletedEvent(ok=False) so run_impl yields it and returns early before
    spawning the subprocess."""
    runner = ClaudeRunner(claude_cmd="claude")

    # Stub mem_available_kb to return 100 MB (well below the 500 MB block)
    from untether.utils import proc_diag

    monkeypatch.setattr(proc_diag, "mem_available_kb", lambda: 100 * 1024)

    # Stub load_settings_if_exists to return default watchdog settings
    from untether import settings as settings_module
    from untether.settings import WatchdogSettings

    class _Fake:
        watchdog = WatchdogSettings()  # defaults: warn=2000, block=500

    monkeypatch.setattr(
        settings_module,
        "load_settings_if_exists",
        lambda: (_Fake(), tmp_path / "untether.toml"),
    )

    result = runner._check_prespawn_ram_guard(resume=None)
    assert result is not None
    assert result.ok is False
    assert "Insufficient RAM" in (result.error or "")
    assert "100 MB" in (result.error or "")
    assert "500 MB" in (result.error or "")


def test_prespawn_ram_guard_allows_when_above_threshold(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Healthy host → guard returns None → normal spawn proceeds."""
    runner = ClaudeRunner(claude_cmd="claude")

    from untether import settings as settings_module
    from untether.settings import WatchdogSettings
    from untether.utils import proc_diag

    monkeypatch.setattr(proc_diag, "mem_available_kb", lambda: 8 * 1024 * 1024)

    class _Fake:
        watchdog = WatchdogSettings()

    monkeypatch.setattr(
        settings_module,
        "load_settings_if_exists",
        lambda: (_Fake(), tmp_path / "untether.toml"),
    )

    assert runner._check_prespawn_ram_guard(resume=None) is None


def test_prespawn_ram_guard_disabled_when_both_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """warn=0 and block=0 disables the guard entirely — no /proc read."""
    runner = ClaudeRunner(claude_cmd="claude")

    from untether import settings as settings_module
    from untether.settings import WatchdogSettings
    from untether.utils import proc_diag

    called = {"mem": False}

    def _fail_if_called() -> int | None:
        called["mem"] = True
        return 10

    monkeypatch.setattr(proc_diag, "mem_available_kb", _fail_if_called)

    class _Fake:
        watchdog = WatchdogSettings(prespawn_ram_warn_mb=0, prespawn_ram_block_mb=0)

    monkeypatch.setattr(
        settings_module,
        "load_settings_if_exists",
        lambda: (_Fake(), tmp_path / "untether.toml"),
    )

    assert runner._check_prespawn_ram_guard(resume=None) is None
    assert called["mem"] is False  # guard short-circuited before proc read


def test_prespawn_ram_guard_warn_only_does_not_block(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Between block and warn thresholds → logged warning but guard returns
    None so the spawn proceeds."""
    runner = ClaudeRunner(claude_cmd="claude")

    from untether import settings as settings_module
    from untether.settings import WatchdogSettings
    from untether.utils import proc_diag

    monkeypatch.setattr(proc_diag, "mem_available_kb", lambda: 1500 * 1024)

    class _Fake:
        watchdog = WatchdogSettings()  # warn=2000, block=500

    monkeypatch.setattr(
        settings_module,
        "load_settings_if_exists",
        lambda: (_Fake(), tmp_path / "untether.toml"),
    )

    # 1500 < 2000 warn threshold, but >= 500 block — should warn, not block
    assert runner._check_prespawn_ram_guard(resume=None) is None


# ---------------------------------------------------------------------------
# #838 — ClaudeRunner.run_impl overrides the base method: the guard must run
# ---------------------------------------------------------------------------


def _838_settings(monkeypatch: pytest.MonkeyPatch, tmp_path, **watchdog_kw) -> None:
    from untether import settings as settings_module
    from untether.settings import WatchdogSettings

    class _Fake:
        watchdog = WatchdogSettings(**watchdog_kw)

    monkeypatch.setattr(
        settings_module,
        "load_settings_if_exists",
        lambda: (_Fake(), tmp_path / "untether.toml"),
    )


class _838Spawned(Exception):
    """Raised by the patched manage_subprocess: the spawn was reached."""


def _838_patch_spawn(monkeypatch: pytest.MonkeyPatch, *, allow: bool) -> dict:
    seen = {"spawned": 0}

    class _Mgr:
        async def __aenter__(self) -> object:
            seen["spawned"] += 1
            raise _838Spawned()

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

    def fake_manage_subprocess(*args: object, **kwargs: object) -> _Mgr:
        _ = args, kwargs
        if not allow:
            raise AssertionError("manage_subprocess reached despite a guard block")
        return _Mgr()

    monkeypatch.setattr(claude_runner, "manage_subprocess", fake_manage_subprocess)
    return seen


async def _838_collect(runner: ClaudeRunner, resume: ResumeToken | None = None):
    events: list = []
    with contextlib.suppress(_838Spawned):
        events.extend([evt async for evt in runner.run_impl("hi", resume)])
    return events


@pytest.mark.anyio
async def test_838_run_impl_blocks_before_spawn_on_low_ram(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from structlog.testing import capture_logs

    from untether.utils import proc_diag

    _838_settings(monkeypatch, tmp_path)
    monkeypatch.setattr(proc_diag, "mem_available_kb", lambda: 100 * 1024)
    _838_patch_spawn(monkeypatch, allow=False)
    runner = ClaudeRunner(claude_cmd="claude", permission_mode="acceptEdits")

    with capture_logs() as logs:
        events = await _838_collect(runner)

    assert len(events) == 1
    evt = events[0]
    assert isinstance(evt, CompletedEvent)
    assert evt.ok is False
    assert "Insufficient RAM" in (evt.error or "")
    assert evt.usage == {"prespawn_blocked": "ram"}
    blocked = [r for r in logs if r["event"] == "subprocess.prespawn.ram_blocked"]
    assert blocked and blocked[0]["engine"] == "claude"
    assert blocked[0]["log_level"] == "warning"  # #1388
    assert not [r for r in logs if r["event"] == "runner.start"]


@pytest.mark.anyio
async def test_838_concurrency_blocked_for_claude(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from structlog.testing import capture_logs

    from untether.utils import subprocess as sp

    _838_settings(monkeypatch, tmp_path, max_concurrent_engine_runs=1)
    _838_patch_spawn(monkeypatch, allow=False)
    runner = ClaudeRunner(claude_cmd="claude", permission_mode="acceptEdits")
    sp._incr_live_engine_subprocesses(1)
    try:
        with capture_logs() as logs:
            events = await _838_collect(runner)
    finally:
        sp._incr_live_engine_subprocesses(-1)

    assert len(events) == 1
    assert isinstance(events[0], CompletedEvent)
    assert "Too many engine runs open on this host (1/1)" in (events[0].error or "")
    assert events[0].usage == {"prespawn_blocked": "concurrency"}
    blocked = [
        r for r in logs if r["event"] == "subprocess.prespawn.concurrency_blocked"
    ]
    assert blocked
    assert blocked[0]["engine"] == "claude"
    assert blocked[0]["live_runs"] == 1
    assert "idle_live_sessions" not in blocked[0]


@pytest.mark.anyio
async def test_838_blocked_resume_registers_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import pty

    from untether.utils import proc_diag

    _838_settings(monkeypatch, tmp_path)
    monkeypatch.setattr(proc_diag, "mem_available_kb", lambda: 100 * 1024)
    _838_patch_spawn(monkeypatch, allow=False)

    def _no_pty() -> tuple[int, int]:
        raise AssertionError("PTY opened despite a guard block")

    monkeypatch.setattr(pty, "openpty", _no_pty)
    before_req = dict(claude_runner._REQUEST_TO_SESSION)
    before_live = dict(claude_runner._LIVE_SESSIONS)
    # Legacy (PTY) mode: no permission_mode.
    runner = ClaudeRunner(claude_cmd="claude")
    token = ResumeToken(engine="claude", value="sess-838")

    events = await _838_collect(runner, token)

    assert len(events) == 1
    assert isinstance(events[0], CompletedEvent)
    assert events[0].resume == token
    assert "sess-838" not in claude_runner._ACTIVE_RUNNERS
    assert before_req == claude_runner._REQUEST_TO_SESSION
    assert before_live == claude_runner._LIVE_SESSIONS


@pytest.mark.anyio
async def test_838_warn_tier_still_spawns(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from structlog.testing import capture_logs

    from untether.utils import proc_diag

    _838_settings(monkeypatch, tmp_path)
    monkeypatch.setattr(proc_diag, "mem_available_kb", lambda: 1500 * 1024)
    seen = _838_patch_spawn(monkeypatch, allow=True)
    runner = ClaudeRunner(claude_cmd="claude", permission_mode="acceptEdits")

    with capture_logs() as logs:
        await _838_collect(runner)

    assert seen["spawned"] == 1
    warn = [r for r in logs if r["event"] == "subprocess.prespawn.ram_warning"]
    assert warn and warn[0]["engine"] == "claude"


@pytest.mark.anyio
async def test_838_guard_disabled_spawns(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from structlog.testing import capture_logs

    _838_settings(
        monkeypatch,
        tmp_path,
        prespawn_ram_warn_mb=0,
        prespawn_ram_block_mb=0,
        max_concurrent_engine_runs=0,
    )
    seen = _838_patch_spawn(monkeypatch, allow=True)
    runner = ClaudeRunner(claude_cmd="claude", permission_mode="acceptEdits")

    with capture_logs() as logs:
        await _838_collect(runner)

    assert seen["spawned"] == 1
    assert not [r for r in logs if str(r["event"]).startswith("subprocess.prespawn")]


def test_838_idle_live_sessions_in_log_and_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from structlog.testing import capture_logs

    from untether.utils import subprocess as sp

    _838_settings(monkeypatch, tmp_path, max_concurrent_engine_runs=1)
    state = ClaudeStreamState()
    state.completed_turns = 1
    state.turn_open = False
    session = claude_runner.LiveSession(session_id="idle-838", state=state, stdin=None)
    assert session.idle
    monkeypatch.setitem(claude_runner._LIVE_SESSIONS, "idle-838", session)
    assert claude_runner.idle_live_session_count() == 1

    # Any engine names them: the block below is a Codex spawn.
    from untether.runners.codex import CodexRunner

    codex = CodexRunner(codex_cmd="codex", extra_args=[])
    sp._incr_live_engine_subprocesses(1)
    try:
        with capture_logs() as logs:
            result = codex._check_prespawn_ram_guard(resume=None)
    finally:
        sp._incr_live_engine_subprocesses(-1)

    assert result is not None
    assert "1 idle Claude session(s)" in (result.error or "")
    blocked = [
        r for r in logs if r["event"] == "subprocess.prespawn.concurrency_blocked"
    ]
    assert blocked[0]["engine"] == "codex"
    assert blocked[0]["idle_live_sessions"] == 1

    session.closing = True
    assert claude_runner.idle_live_session_count() == 0


def _838_blocked_codex_spawn(live_runs: int):
    """One Codex pre-spawn check with ``live_runs`` engine processes counted."""
    from structlog.testing import capture_logs

    from untether.runners.codex import CodexRunner
    from untether.utils import subprocess as sp

    codex = CodexRunner(codex_cmd="codex", extra_args=[])
    sp._incr_live_engine_subprocesses(live_runs)
    try:
        with capture_logs() as logs:
            result = codex._check_prespawn_ram_guard(resume=None)
    finally:
        sp._incr_live_engine_subprocesses(-live_runs)
    blocked = [
        r for r in logs if r["event"] == "subprocess.prespawn.concurrency_blocked"
    ]
    return result, blocked


def _838_idle_claude_session(monkeypatch: pytest.MonkeyPatch, sid: str) -> None:
    state = ClaudeStreamState()
    state.completed_turns = 1
    state.turn_open = False
    session = claude_runner.LiveSession(session_id=sid, state=state, stdin=None)
    assert session.idle
    monkeypatch.setitem(claude_runner._LIVE_SESSIONS, sid, session)


def test_prespawn_message_claude_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """#977: the idle count comes through the live-session seam; the log line
    stays exactly as #838 shipped it (#1195: host-wide wording and advice)."""
    _838_settings(monkeypatch, tmp_path, max_concurrent_engine_runs=2)
    _838_idle_claude_session(monkeypatch, "idle-977-a")
    _838_idle_claude_session(monkeypatch, "idle-977-b")

    result, blocked = _838_blocked_codex_spawn(2)

    assert result is not None
    assert result.error == (
        "🛑 Too many engine runs open on this host (2/2, including 2 idle "
        "Claude session(s) kept open for background work — they close on "
        "their own). Wait a minute and send it again, or /cancel a run in the "
        "chat that started it."
    )
    assert result.usage == {"prespawn_blocked": "concurrency"}
    assert len(blocked) == 1
    assert blocked[0] == {
        "event": "subprocess.prespawn.concurrency_blocked",
        "log_level": "error",
        "logger_name": "untether.runners.codex",
        "engine": "codex",
        "live_runs": 2,
        "max_runs": 2,
        "idle_live_sessions": 2,
    }


def test_prespawn_message_without_idle_sessions(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _838_settings(monkeypatch, tmp_path, max_concurrent_engine_runs=1)

    result, blocked = _838_blocked_codex_spawn(1)

    assert result is not None
    assert result.error == (
        "🛑 Too many engine runs open on this host (1/1). Wait a minute and "
        "send it again, or /cancel a run in the chat that started it."
    )
    assert "idle_live_sessions" not in blocked[0]


def test_prespawn_message_mixed_engines_generic(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """#977: once another engine holds idle live sessions too, the message
    stops calling them Claude's. No such backend ships yet."""
    from untether import live_sessions

    class _OtherLive:
        engine = "other"

        def idle_count(self) -> int:
            return 2

    _838_settings(monkeypatch, tmp_path, max_concurrent_engine_runs=3)
    _838_idle_claude_session(monkeypatch, "idle-977-c")
    monkeypatch.setitem(live_sessions._BACKENDS, "other", _OtherLive())

    result, blocked = _838_blocked_codex_spawn(3)

    assert result is not None
    assert ", including 3 idle live session(s) kept open" in (result.error or "")
    assert "Claude" not in (result.error or "")
    assert blocked[0]["idle_live_sessions"] == 3


# ---------------------------------------------------------------------------
# #478 / #205 — claude runner.start log must NOT carry prompt content at INFO
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_runner_start_does_not_log_prompt_at_info(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#478: ClaudeRunner.run_impl emits ``runner.start`` at INFO with only
    ``prompt_len`` + ``args`` (no ``prompt`` field). The prompt preview
    moves to a DEBUG ``runner.start_prompt`` companion event so credentials
    or PII never surface at the broadly-accessible INFO tier (#205).
    Regression-locks the duplicate INFO call inside the claude override
    that was missed when the base runner was fixed.
    """
    from structlog.testing import capture_logs

    class _BoomManager:
        async def __aenter__(self) -> object:
            raise RuntimeError("stop_after_log")

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

    def fake_manage_subprocess(*args: object, **kwargs: object) -> _BoomManager:
        _ = args, kwargs
        return _BoomManager()

    monkeypatch.setattr(claude_runner, "manage_subprocess", fake_manage_subprocess)

    # Force control-channel mode (production default). Without a
    # permission_mode, build_args falls back to legacy ``-p <prompt>``
    # which puts the prompt into argv — covered separately below.
    runner = ClaudeRunner(claude_cmd="claude", permission_mode="acceptEdits")
    # Distinctive sentinel that won't collide with legitimate env var names
    # (e.g., GEMINI_API_KEY) which appear redacted in args=[...].
    sentinel = "ZAPHOD-PROMPT-SECRET-XYZZY-9876"
    secret_prompt = f"sensitive content: {sentinel} run my task"

    with capture_logs() as logs, contextlib.suppress(RuntimeError):
        async for _evt in runner.run_impl(secret_prompt, None):
            pass

    start_events = [r for r in logs if r.get("event") == "runner.start"]
    assert start_events, "runner.start INFO event must fire"
    for record in start_events:
        # Prompt content must NOT appear in the INFO log under any field name.
        assert "prompt" not in record, (
            f"runner.start at INFO leaked 'prompt' field: {record!r}"
        )
        assert "prompt_preview" not in record
        # But length should be there for ops visibility.
        assert record.get("prompt_len") == len(secret_prompt)
        # ``args`` is part of the base-runner contract — claude override
        # should mirror it so subprocess invocation is visible.
        assert "args" in record
        # The literal prompt sentinel must not appear anywhere in the record.
        assert sentinel not in str(record), (
            f"runner.start INFO leaked prompt sentinel: {record!r}"
        )
        # And `env -i KEY=VAL` pairs in args must be redacted (#361) so
        # secrets passed via env-wrap don't surface even when ``args`` is
        # logged. Spot-check on a known-redacted name from the env policy.
        args_str = str(record.get("args"))
        if "BWS_ACCESS_TOKEN" in args_str:
            assert "BWS_ACCESS_TOKEN=***" in args_str, (
                f"env -i pair should be redacted: {args_str}"
            )


@pytest.mark.anyio
async def test_runner_start_redacts_legacy_mode_prompt_in_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#478: in legacy ``-p <prompt>`` mode (no permission_mode set), the
    prompt sits as the last argv element after ``--``. The runner.start INFO
    log must redact at the ``--`` boundary so prompt content still doesn't
    reach INFO. Covers the path where _effective_permission_mode() is None.
    """
    from structlog.testing import capture_logs

    class _BoomManager:
        async def __aenter__(self) -> object:
            raise RuntimeError("stop_after_log")

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

    def fake_manage_subprocess(*args: object, **kwargs: object) -> _BoomManager:
        _ = args, kwargs
        return _BoomManager()

    monkeypatch.setattr(claude_runner, "manage_subprocess", fake_manage_subprocess)

    # No permission_mode → legacy ``-p`` path, prompt lands in argv.
    runner = ClaudeRunner(claude_cmd="claude")
    sentinel = "ZAPHOD-LEGACY-SECRET-XYZZY-9876"
    secret_prompt = f"top-secret legacy: {sentinel} run the task"

    with capture_logs() as logs, contextlib.suppress(RuntimeError):
        async for _evt in runner.run_impl(secret_prompt, None):
            pass

    start_events = [r for r in logs if r.get("event") == "runner.start"]
    assert start_events, "runner.start INFO event must fire"
    for record in start_events:
        # The literal prompt sentinel must NOT leak through args.
        assert sentinel not in str(record), (
            f"runner.start INFO leaked prompt sentinel via legacy args: {record!r}"
        )
        args = record.get("args") or []
        # Legacy mode appends ``--`` then the prompt; we replace the prompt
        # with a placeholder string so reviewers can still tell the run was
        # in legacy mode without exposing prompt content.
        assert "--" in args
        assert "<prompt redacted>" in args


# ---------------------------------------------------------------------------
# #347 — background-task tracking (Monitor / Bash-bg / Agent-bg /
# ScheduleWakeup / RemoteTrigger)
# ---------------------------------------------------------------------------


def _make_tool_use_event(
    name: str, tool_id: str, tool_input: dict | None = None
) -> dict:
    return {
        "type": "assistant",
        "message": {
            "id": "msg_1",
            "content": [
                {
                    "type": "tool_use",
                    "id": tool_id,
                    "name": name,
                    "input": tool_input or {},
                }
            ],
        },
    }


def _make_tool_result_event(
    tool_use_id: str, content: str = "ok", *, is_error: bool = False
) -> dict:
    return {
        "type": "user",
        "message": {
            "id": "msg_r",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": content,
                    "is_error": is_error,
                }
            ],
        },
    }


def test_monitor_tool_registers_live_monitor() -> None:
    """Monitor with timeout_ms registers a dated entry in live_monitors."""
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(
            _make_tool_use_event("Monitor", "toolu_M1", {"timeout_ms": 60_000})
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert "toolu_M1" in state.live_monitors
    # Deadline should be in the future by ~60s
    assert state.live_monitors["toolu_M1"] > 0


def _register_monitor(state: ClaudeStreamState, tool_id: str, timeout_ms: int) -> None:
    translate_claude_event(
        _decode_event(
            _make_tool_use_event("Monitor", tool_id, {"timeout_ms": timeout_ms})
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )


def _feed_tool_result(
    state: ClaudeStreamState,
    tool_id: str,
    content: str = "ok",
    *,
    is_error: bool = False,
) -> None:
    translate_claude_event(
        _decode_event(_make_tool_result_event(tool_id, content, is_error=is_error)),
        title="claude",
        state=state,
        factory=state.factory,
    )


def test_monitor_interim_tool_result_does_not_clear() -> None:
    """#374: while a Monitor's deadline is live, every interim stdout line keeps the
    handle so stall-suppression keeps firing. Crucially this holds even when the
    stdout text contains words like "completed"/"done" — the result is arbitrary
    command stdout, so we deliberately do NOT treat such words as terminal (doing so
    would re-introduce the very bug this fixes when a build prints "Done")."""
    state = ClaudeStreamState()
    _register_monitor(state, "toolu_M1", 60_000)
    assert "toolu_M1" in state.live_monitors

    _feed_tool_result(state, "toolu_M1", "still running… 3 events seen")
    assert "toolu_M1" in state.live_monitors
    # stdout that happens to say "Done"/"completed" must NOT false-clear.
    _feed_tool_result(state, "toolu_M1", "Build step 2 completed. Done in 3.2s")
    assert "toolu_M1" in state.live_monitors


def test_monitor_error_result_clears() -> None:
    """#374: an errored Monitor result is terminal regardless of deadline."""
    state = ClaudeStreamState()
    _register_monitor(state, "toolu_M3", 60_000)
    _feed_tool_result(state, "toolu_M3", "boom", is_error=True)
    assert "toolu_M3" not in state.live_monitors


def test_monitor_expired_deadline_result_clears() -> None:
    """#374: once the Monitor's own timeout deadline has passed, a (late) result is
    terminal — the bounded ``timeout_ms`` window is the reliable cleanup signal."""
    import time

    state = ClaudeStreamState()
    _register_monitor(state, "toolu_M4", 60_000)
    # Simulate the deadline having already elapsed.
    state.live_monitors["toolu_M4"] = time.monotonic() - 1.0
    _feed_tool_result(state, "toolu_M4", "still running")
    assert "toolu_M4" not in state.live_monitors


def test_monitor_unknown_deadline_tool_result_clears() -> None:
    """#374: a Monitor with an unknown deadline (0.0) clears on first result —
    there is no expiry backstop, so deferring would leak the handle."""
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(_make_tool_use_event("Monitor", "toolu_M0", {})),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.live_monitors.get("toolu_M0") == 0.0
    _feed_tool_result(state, "toolu_M0", "still running")
    assert "toolu_M0" not in state.live_monitors


def test_foreground_tool_result_still_clears() -> None:
    """#374: non-Monitor tool_results keep the pre-#374 clear-on-result behaviour."""
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(
            _make_tool_use_event(
                "Bash", "toolu_B1", {"command": "sleep 60", "run_in_background": True}
            )
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert "toolu_B1" in state.live_bg_bashes
    _feed_tool_result(state, "toolu_B1", "running in background")
    assert "toolu_B1" not in state.live_bg_bashes


def test_bash_bg_registers_when_run_in_background_true() -> None:
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(
            _make_tool_use_event(
                "Bash", "toolu_B1", {"command": "sleep 60", "run_in_background": True}
            )
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert "toolu_B1" in state.live_bg_bashes


def test_bash_without_run_in_background_is_not_tracked() -> None:
    """A foreground Bash call must NOT land in live_bg_bashes — otherwise
    every Claude command would pollute the background set."""
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(_make_tool_use_event("Bash", "toolu_B2", {"command": "ls"})),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert "toolu_B2" not in state.live_bg_bashes


def test_agent_bg_tracked_unless_explicitly_foreground() -> None:
    """#646: background is the upstream default — only an explicit
    ``run_in_background=False`` opts out."""
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(
            _make_tool_use_event(
                "Agent", "toolu_A1", {"task": "...", "run_in_background": True}
            )
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert "toolu_A1" in state.live_bg_agents

    state2 = ClaudeStreamState()
    translate_claude_event(
        _decode_event(
            _make_tool_use_event(
                "Agent", "toolu_A2", {"task": "...", "run_in_background": False}
            )
        ),
        title="claude",
        state=state2,
        factory=state2.factory,
    )
    assert "toolu_A2" not in state2.live_bg_agents


def test_374_task_tool_registers_background_handle() -> None:
    """#374: Task with run_in_background=True should register in live_bg_agents
    and set background_observed flag, just like Agent."""
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(
            _make_tool_use_event(
                "Task", "toolu_T1", {"task": "...", "run_in_background": True}
            )
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert "toolu_T1" in state.live_bg_agents
    assert state.background_observed is True


def test_374_task_tool_foreground_not_registered() -> None:
    """#374/#646: Task with an explicit run_in_background=False should NOT
    register in live_bg_agents and should NOT set background_observed.

    Pre-#646 this case was expressed by *omitting* the key; omission now means
    background (the upstream default), so opting out must be explicit.
    """
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(
            _make_tool_use_event(
                "Task", "toolu_T2", {"task": "...", "run_in_background": False}
            )
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert "toolu_T2" not in state.live_bg_agents
    assert state.background_observed is False


# ---------------------------------------------------------------------------
# #646 — default-background subagent registration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tool_name", ["Agent", "Task"])
@pytest.mark.parametrize(
    ("raw_input", "expect_background"),
    [
        # The real shape emitted by Claude Code: no run_in_background key at
        # all. 11/11 Agent calls across the 5 sessions quarantined on nsd
        # 2026-07-18 looked exactly like this.
        ({"description": "Explore canon doc", "subagent_type": "Explore"}, True),
        # Explicit opt-in stays background.
        ({"task": "...", "run_in_background": True}, True),
        # Only a literal False opts out.
        ({"task": "...", "run_in_background": False}, False),
        # Malformed / null values fall back to the upstream default rather
        # than silently forfeiting the handle — over-registering is bounded by
        # BG_AGENT_MAX_KEEP_S, under-registering force-kills live work.
        ({"task": "...", "run_in_background": None}, True),
        ({"task": "...", "run_in_background": "false"}, True),
        ({"task": "...", "run_in_background": 0}, True),
    ],
)
def test_646_agent_background_registration_tristate(
    tool_name: str, raw_input: dict, expect_background: bool
) -> None:
    """#646: an omitted ``run_in_background`` means BACKGROUND, not foreground.

    The pre-#646 predicate was ``bool(raw_input.get("run_in_background"))``,
    which read omission as foreground and so never registered a real subagent.
    That left ``has_live_background_work()`` False, applied the 60s limbo grace
    instead of the full post-result timeout, force-killed a subprocess whose
    subagents were still working, and let the #632 forced-teardown path
    quarantine a healthy session.
    """
    state = ClaudeStreamState()
    tool_id = f"toolu_{tool_name}_646"
    translate_claude_event(
        _decode_event(_make_tool_use_event(tool_name, tool_id, raw_input)),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert (tool_id in state.live_bg_agents) is expect_background
    assert state.background_observed is expect_background
    assert has_live_background_work(state) is expect_background
    if expect_background:
        # Registration must always come with a bounded age-out (#374).
        assert state.bg_agent_deadlines[tool_id] > time.monotonic()


def test_646_default_background_agent_is_bounded() -> None:
    """#646: an implicitly-background handle still ages out at
    BG_AGENT_MAX_KEEP_S — it must not pin the watchdog forever."""
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(
            _make_tool_use_event("Agent", "toolu_A646", {"subagent_type": "Explore"})
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert has_live_background_work(state) is True

    # Expire the handle: past its deadline it no longer counts as live.
    state.bg_agent_deadlines["toolu_A646"] = time.monotonic() - 1.0
    assert has_live_background_work(state) is False


def test_646_bash_still_requires_explicit_opt_in() -> None:
    """#646 must not leak into Bash — its run_in_background flag is genuinely
    opt-in upstream, so a plain command stays foreground."""
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(_make_tool_use_event("Bash", "toolu_B646", {"command": "ls"})),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert "toolu_B646" not in state.live_bg_bashes
    assert state.background_observed is False


# ---------------------------------------------------------------------------
# #374 rc7 — bounded keep for background-agent handles (W3 Task 2)
# ---------------------------------------------------------------------------


def _register_bg_agent(
    state: ClaudeStreamState, tool_id: str, tool_name: str = "Agent"
) -> None:
    translate_claude_event(
        _decode_event(
            _make_tool_use_event(
                tool_name, tool_id, {"task": "...", "run_in_background": True}
            )
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )


def test_374_bg_agent_handle_kept_across_interim_result() -> None:
    """#374 rc7: an Agent-bg handle survives a non-error interim tool_result.

    This is the same premature-drain bug the Monitor #374 fix addressed:
    clearing on the first interim result poisons the "no live background
    work" signal (`has_live_background_work`), which feeds both the #346
    wedge detector and the empty-resume auto-continue heuristic (#596)."""
    state = ClaudeStreamState()
    _register_bg_agent(state, "toolu_a1", "Agent")
    assert "toolu_a1" in state.live_bg_agents

    interim = claude_schema.StreamToolResultBlock(
        tool_use_id="toolu_a1", content="still working", is_error=False
    )
    assert claude_runner._is_terminal_tool_result(interim, state, "toolu_a1") is False

    _feed_tool_result(state, "toolu_a1", "still working")
    assert "toolu_a1" in state.live_bg_agents
    assert "toolu_a1" in state.bg_agent_deadlines


def test_374_bg_agent_error_result_is_terminal() -> None:
    """#374 rc7: an is_error=True result IS terminal for a bg agent
    regardless of the bounded deadline still being in the future."""
    state = ClaudeStreamState()
    _register_bg_agent(state, "toolu_a2", "Agent")

    err = claude_schema.StreamToolResultBlock(
        tool_use_id="toolu_a2", content="boom", is_error=True
    )
    assert claude_runner._is_terminal_tool_result(err, state, "toolu_a2") is True

    _feed_tool_result(state, "toolu_a2", "boom", is_error=True)
    assert "toolu_a2" not in state.live_bg_agents
    assert "toolu_a2" not in state.bg_agent_deadlines


def test_374_bg_agent_handle_ages_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """#374 rc7: once BG_AGENT_MAX_KEEP_S has elapsed, a (late) non-error
    interim result IS terminal — the bounded deadline is the safety net
    against a permanent hang when Agent/Task never emits an explicit
    completion signal (KillShell / subprocess-exit reconciliation is the
    v0.35.5 refactor, #573)."""
    fake_now = [10_000.0]
    monkeypatch.setattr(claude_runner.time, "monotonic", lambda: fake_now[0])

    state = ClaudeStreamState()
    _register_bg_agent(state, "toolu_a3", "Agent")

    fake_now[0] += claude_runner.BG_AGENT_MAX_KEEP_S + 1.0
    interim = claude_schema.StreamToolResultBlock(
        tool_use_id="toolu_a3", content="still working", is_error=False
    )
    assert claude_runner._is_terminal_tool_result(interim, state, "toolu_a3") is True


def test_374_bg_agent_expired_not_live_work(monkeypatch: pytest.MonkeyPatch) -> None:
    """#374 rc7: has_live_background_work must age bg-agent handles out
    identically to Monitor/wakeup deadlines — otherwise the #346 wedge
    detector (and everything downstream that treats "no live background
    work" as "safe to drain") waits forever for a tool_result that may
    never arrive."""
    from untether.runners.claude import has_live_background_work

    fake_now = [20_000.0]
    monkeypatch.setattr(claude_runner.time, "monotonic", lambda: fake_now[0])

    state = ClaudeStreamState()
    _register_bg_agent(state, "toolu_a4", "Agent")
    assert has_live_background_work(state) is True

    fake_now[0] += claude_runner.BG_AGENT_MAX_KEEP_S + 1.0
    assert has_live_background_work(state) is False


def test_374_clear_pops_deadline() -> None:
    """#374 rc7: _clear_background_handle must pop bg_agent_deadlines
    alongside the live_bg_agents discard, so a terminal clear empties both
    parallel structures rather than leaking a stale deadline entry."""
    state = ClaudeStreamState()
    _register_bg_agent(state, "toolu_a5", "Agent")
    assert "toolu_a5" in state.live_bg_agents
    assert "toolu_a5" in state.bg_agent_deadlines

    claude_runner._clear_background_handle(state, "toolu_a5", is_terminal=True)
    assert "toolu_a5" not in state.live_bg_agents
    assert "toolu_a5" not in state.bg_agent_deadlines


def test_374_task_bg_gets_same_deadline_treatment() -> None:
    """#374 rc7: Task-bg gets the identical bounded-keep treatment as
    Agent-bg — both register through the same live_bg_agents /
    bg_agent_deadlines path in _register_background_handle."""
    state = ClaudeStreamState()
    _register_bg_agent(state, "toolu_t1", "Task")
    assert "toolu_t1" in state.live_bg_agents
    assert "toolu_t1" in state.bg_agent_deadlines

    interim = claude_schema.StreamToolResultBlock(
        tool_use_id="toolu_t1", content="still working", is_error=False
    )
    assert claude_runner._is_terminal_tool_result(interim, state, "toolu_t1") is False


def test_schedule_wakeup_tracked_with_deadline() -> None:
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(
            _make_tool_use_event("ScheduleWakeup", "toolu_W1", {"delay_ms": 120_000})
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert "toolu_W1" in state.live_wakeups


def test_schedule_wakeup_reads_delaySeconds_field() -> None:
    """#481: real Claude Code stream-json emits ``delaySeconds`` (#289).

    Previous code only read ``delay_ms``/``timeout_ms`` so production
    deadlines fell to 0.0 (countdown rendering broken). Verify the new
    code path: a 60s wakeup yields a ``deadline`` ~60s in the future.
    """
    import time

    state = ClaudeStreamState()
    before = time.monotonic()
    translate_claude_event(
        _decode_event(
            _make_tool_use_event("ScheduleWakeup", "toolu_W2", {"delaySeconds": 60})
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    after = time.monotonic()
    deadline = state.live_wakeups["toolu_W2"]
    # 60s wakeup → deadline between (before + 60) and (after + 60).
    assert before + 60.0 <= deadline <= after + 60.0


def test_schedule_wakeup_delay_ms_fallback_still_works() -> None:
    """Backward-compat: delay_ms fallback still produces a valid deadline."""
    import time

    state = ClaudeStreamState()
    before = time.monotonic()
    translate_claude_event(
        _decode_event(
            _make_tool_use_event("ScheduleWakeup", "toolu_W3", {"delay_ms": 30_000})
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    deadline = state.live_wakeups["toolu_W3"]
    # 30s wakeup via delay_ms fallback.
    assert before + 30.0 <= deadline <= time.monotonic() + 30.0


def test_post_result_closing_state_initial_values() -> None:
    """#470: ClaudeStreamState carries the new closing-message signal fields."""
    state = ClaudeStreamState()
    assert state.post_result_closed_at is None
    assert state.post_result_idle_minutes == 0.0
    assert state.post_result_closing_sent is False


def test_remote_trigger_tracked_as_set_member() -> None:
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(
            _make_tool_use_event("RemoteTrigger", "toolu_R1", {"target": "other-chat"})
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert "toolu_R1" in state.live_remote_triggers


def test_background_observed_defaults_false() -> None:
    """#631 (W5-diag): a fresh ClaudeStreamState has not observed any
    background-task primitive yet."""
    state = ClaudeStreamState()
    assert state.background_observed is False


def test_background_observed_set_by_register_background_handle() -> None:
    """#631 (W5-diag): registering ANY recognised background-task primitive
    (Monitor / Bash-bg / Agent-bg / ScheduleWakeup / RemoteTrigger) sets the
    sticky `background_observed` flag on the ClaudeStreamState — the object
    `_register_background_handle` actually receives (it has no access to
    the engine-agnostic JsonlStreamState). This is the flag the bridge's
    runner.empty_result diagnostic reads via the JsonlStreamState mirror
    set in runner.py's `_handle_jsonl_line`."""
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(
            _make_tool_use_event("RemoteTrigger", "toolu_R2", {"target": "other-chat"})
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.background_observed is True


def test_background_observed_not_set_by_foreground_tool() -> None:
    """#631 (W5-diag): an ordinary (non-backgrounded) tool call must NOT
    flip the flag — it only signals genuine background-task primitives."""
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(
            _make_tool_use_event("Bash", "toolu_FG1", {"command": "echo hi"})
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.background_observed is False


def test_handle_jsonl_line_mirrors_background_observed_onto_stream() -> None:
    """#631 (W5-diag): `_register_background_handle` only ever sees the
    engine-specific ClaudeStreamState — it has no access to the generic
    JsonlStreamState the bridge reads (`edits.stream`). The mirror-set lives
    in runner.py's `_handle_jsonl_line`, the one place both objects are in
    scope after `translate()` runs. This exercises that wiring end-to-end
    (JSONL bytes in, mirrored flag out) rather than just the ClaudeStreamState
    side already covered above."""
    import json

    from untether.runner import JsonlStreamState
    from untether.runners.claude import ClaudeRunner

    runner = ClaudeRunner(claude_cmd="claude")
    state = ClaudeStreamState()
    stream = JsonlStreamState(expected_session=None)
    assert stream.background_observed is False

    # Build the same fully-populated payload `_decode_event` produces (this
    # helper feeds raw bytes straight to `decode_stream_json_line`, which is
    # strict about required msgspec fields — unlike `_decode_event`, which
    # only fills defaults before decoding).
    payload = _make_tool_use_event("Monitor", "toolu_MIR1", {"timeout_ms": 60_000})
    payload["uuid"] = "uuid"
    payload["session_id"] = "session"
    payload["message"]["role"] = "assistant"
    payload["message"]["model"] = "claude"
    raw_line = json.dumps(payload).encode("utf-8")

    runner._handle_jsonl_line(
        raw_line=raw_line,
        stream=stream,
        state=state,
        resume=None,
        logger=_RecordingLogger(),
        pid=1,
    )

    assert state.background_observed is True
    assert stream.background_observed is True


def test_has_live_background_work_empty() -> None:
    from untether.runners.claude import has_live_background_work

    state = ClaudeStreamState()
    assert has_live_background_work(state) is False


def test_has_live_background_work_with_bg_bash() -> None:
    """#573 (rc8): bg-bashes now carry a parallel deadline, so the handle must
    be registered with one — as `_register_background_handle` always does —
    rather than by bare set membership."""
    import time

    from untether.runners.claude import BG_BASH_MAX_KEEP_S, has_live_background_work

    state = ClaudeStreamState()
    state.live_bg_bashes.add("toolu_X")
    state.bg_bash_deadlines["toolu_X"] = time.monotonic() + BG_BASH_MAX_KEEP_S
    assert has_live_background_work(state) is True


def test_573_bg_bash_registration_sets_deadline() -> None:
    """The real registration path must populate the deadline — otherwise the
    age-out below can never fire."""
    import time

    from untether.runners.claude import BG_BASH_MAX_KEEP_S

    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(
            _make_tool_use_event("Bash", "toolu_B", {"run_in_background": True})
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert "toolu_B" in state.live_bg_bashes
    deadline = state.bg_bash_deadlines.get("toolu_B")
    assert deadline is not None
    assert deadline <= time.monotonic() + BG_BASH_MAX_KEEP_S + 1


def test_573_bg_bash_ages_out() -> None:
    """A bg-bash whose completion signal never arrives must stop pinning the
    gate. Before rc8 it had no deadline at all, so a single entry kept
    has_live_background_work() True for the rest of the run — suppressing the
    post-result watchdog and leaving the process in the limbo state that gets
    SIGTERM'd and poisons the session (#631/#632)."""
    import time

    from untether.runners.claude import has_live_background_work

    state = ClaudeStreamState()
    state.live_bg_bashes.add("toolu_stale")
    state.bg_bash_deadlines["toolu_stale"] = time.monotonic() - 1.0
    assert has_live_background_work(state) is False


def test_573_remote_trigger_ages_out() -> None:
    import time

    from untether.runners.claude import (
        REMOTE_TRIGGER_MAX_KEEP_S,
        has_live_background_work,
    )

    state = ClaudeStreamState()
    state.live_remote_triggers.add("toolu_R")
    state.remote_trigger_deadlines["toolu_R"] = (
        time.monotonic() + REMOTE_TRIGGER_MAX_KEEP_S
    )
    assert has_live_background_work(state) is True

    state.remote_trigger_deadlines["toolu_R"] = time.monotonic() - 1.0
    assert has_live_background_work(state) is False


def test_573_clear_removes_deadlines() -> None:
    """Deadlines must be popped alongside the handle, or the maps grow
    unboundedly across a long multi-turn session."""
    import time

    from untether.runners.claude import (
        _clear_background_handle,
        has_live_background_work,
    )

    state = ClaudeStreamState()
    state.live_bg_bashes.add("toolu_C")
    state.bg_bash_deadlines["toolu_C"] = time.monotonic() + 600
    state.live_remote_triggers.add("toolu_C")
    state.remote_trigger_deadlines["toolu_C"] = time.monotonic() + 600

    _clear_background_handle(state, "toolu_C", is_terminal=True)

    assert state.bg_bash_deadlines == {}
    assert state.remote_trigger_deadlines == {}
    assert has_live_background_work(state) is False


def test_has_live_background_work_expired_monitor() -> None:
    """A monitor whose deadline has passed should be treated as no longer live."""
    import time

    from untether.runners.claude import has_live_background_work

    state = ClaudeStreamState()
    # deadline 10s in the past
    state.live_monitors["toolu_expired"] = time.monotonic() - 10.0
    assert has_live_background_work(state) is False


def test_background_task_summary_formatting() -> None:
    from untether.runners.claude import background_task_summary

    state = ClaudeStreamState()
    assert background_task_summary(state) is None

    state.live_monitors["a"] = 0.0
    state.live_bg_bashes.add("b")
    # #776: the footer now shares `has_live_background_work`'s counting, so a
    # bg bash needs its parallel deadline (as registration always sets) to
    # count — before, the footer counted it while the gate did not.
    state.bg_bash_deadlines["b"] = time.monotonic() + 999.0
    summary = background_task_summary(state)
    assert summary is not None
    assert "⏳" in summary
    assert "1 watcher" in summary
    assert "1 bg task" in summary

    state.live_monitors["c"] = 0.0
    state.live_bg_agents.add("d")
    # #374: live_bg_agents/bg_agent_deadlines are parallel structures now —
    # a handle with no deadline entry is treated as already expired (not
    # live), so the deadline must be set alongside the set-add here too.
    state.bg_agent_deadlines["d"] = time.monotonic() + 999.0
    summary = background_task_summary(state)
    assert summary is not None
    assert "2 watchers" in summary
    assert "2 bg tasks" in summary


# ---------------------------------------------------------------------------
# #365 MCP catalog observability + proactive refresh
# ---------------------------------------------------------------------------


def _make_system_init_event(
    session_id: str,
    *,
    mcp_servers: list[dict] | None = None,
    tools: list[str] | None = None,
) -> dict:
    payload: dict = {
        "type": "system",
        "subtype": "init",
        "session_id": session_id,
        "uuid": "uuid",
        "cwd": "/tmp",
        "model": "claude-sonnet",
        "tools": tools or ["Bash", "Read"],
        "permissionMode": "default",
        "apiKeySource": "none",
    }
    if mcp_servers is not None:
        payload["mcp_servers"] = mcp_servers
    return payload


def test_catalog_init_snapshots_mcp_servers_when_all_connected() -> None:
    """All-connected system.init captures the snapshot but emits no warning."""
    from structlog.testing import capture_logs

    state = ClaudeStreamState()
    state.factory._resume = ResumeToken(engine=ENGINE, value="sess-1")
    event = _decode_event(
        _make_system_init_event(
            "sess-1",
            mcp_servers=[
                {"name": "pal", "status": "connected"},
                {"name": "github", "status": "connected"},
            ],
        )
    )
    with capture_logs() as logs:
        translate_claude_event(
            event, title="claude", state=state, factory=state.factory
        )

    assert state.initial_mcp_servers == [
        {"name": "pal", "status": "connected"},
        {"name": "github", "status": "connected"},
    ]
    assert state.catalog_staleness_logged == set()
    assert [r for r in logs if r.get("event") == "catalog_staleness.detected"] == []


def test_catalog_init_logs_staleness_warning_for_non_connected() -> None:
    """#595 severity split: ``failed``/``needs-auth`` at init emits the
    catalog_staleness WARNING; ``pending`` is a startup race and logs at
    INFO as ``catalog_staleness.pending`` instead."""
    from structlog.testing import capture_logs

    from untether.runners.claude import _CATALOG_STALENESS_WARNED

    _CATALOG_STALENESS_WARNED.clear()
    state = ClaudeStreamState()
    state.factory._resume = ResumeToken(engine=ENGINE, value="sess-2")
    event = _decode_event(
        _make_system_init_event(
            "sess-2",
            mcp_servers=[
                {"name": "pal", "status": "connected"},
                {"name": "github", "status": "failed"},
                {"name": "jina", "status": "pending"},
            ],
        )
    )
    with capture_logs() as logs:
        translate_claude_event(
            event, title="claude", state=state, factory=state.factory
        )

    warnings = [r for r in logs if r.get("event") == "catalog_staleness.detected"]
    assert len(warnings) == 1
    assert warnings[0]["server"] == "github"
    assert warnings[0]["status"] == "failed"
    assert warnings[0]["session_id"] == "sess-2"
    assert warnings[0]["source"] == "system.init"
    pendings = [r for r in logs if r.get("event") == "catalog_staleness.pending"]
    assert len(pendings) == 1
    assert pendings[0]["server"] == "jina"
    assert pendings[0]["log_level"] == "info"
    # Dedup set mirrors ALL emitted entries (both severities)
    assert ("sess-2", "github", "failed") in state.catalog_staleness_logged
    assert ("sess-2", "jina", "pending") in state.catalog_staleness_logged
    assert ("sess-2", "pal", "connected") not in state.catalog_staleness_logged


def test_catalog_staleness_dedups_across_runs() -> None:
    """#595: a persistently broken connector warns once per process, not
    once per subprocess spawn — fresh ClaudeStreamState (new run) must NOT
    re-warn for the same (server, status)."""
    from structlog.testing import capture_logs

    from untether.runners.claude import _CATALOG_STALENESS_WARNED

    _CATALOG_STALENESS_WARNED.clear()
    event_payload = _make_system_init_event(
        "sess-r1", mcp_servers=[{"name": "gmail", "status": "needs-auth"}]
    )

    state1 = ClaudeStreamState()
    state1.factory._resume = ResumeToken(engine=ENGINE, value="sess-r1")
    with capture_logs() as logs1:
        translate_claude_event(
            _decode_event(event_payload),
            title="claude",
            state=state1,
            factory=state1.factory,
        )

    # Second run: fresh state (this is what happens on every Telegram turn).
    state2 = ClaudeStreamState()
    state2.factory._resume = ResumeToken(engine=ENGINE, value="sess-r2")
    with capture_logs() as logs2:
        translate_claude_event(
            _decode_event(
                _make_system_init_event(
                    "sess-r2", mcp_servers=[{"name": "gmail", "status": "needs-auth"}]
                )
            ),
            title="claude",
            state=state2,
            factory=state2.factory,
        )

    first = [r for r in logs1 if r.get("event") == "catalog_staleness.detected"]
    second = [r for r in logs2 if r.get("event") == "catalog_staleness.detected"]
    assert len(first) == 1
    assert second == []
    suppressed = [r for r in logs2 if r.get("event") == "catalog_staleness.suppressed"]
    assert len(suppressed) == 1


def test_catalog_pending_still_logged_per_run() -> None:
    """#595: pending keeps per-run granularity (INFO) — it is not routed
    through the process-lifetime warning registry."""
    from structlog.testing import capture_logs

    from untether.runners.claude import _CATALOG_STALENESS_WARNED

    _CATALOG_STALENESS_WARNED.clear()
    logs_per_run = []
    for run_idx in (1, 2):
        state = ClaudeStreamState()
        state.factory._resume = ResumeToken(engine=ENGINE, value=f"sess-p{run_idx}")
        with capture_logs() as logs:
            translate_claude_event(
                _decode_event(
                    _make_system_init_event(
                        f"sess-p{run_idx}",
                        mcp_servers=[{"name": "slow", "status": "pending"}],
                    )
                ),
                title="claude",
                state=state,
                factory=state.factory,
            )
        logs_per_run.append(
            [r for r in logs if r.get("event") == "catalog_staleness.pending"]
        )

    assert len(logs_per_run[0]) == 1
    assert len(logs_per_run[1]) == 1


def test_catalog_staleness_dedups_repeated_init() -> None:
    """Re-fired init with same server+status only logs once per session."""
    from structlog.testing import capture_logs

    from untether.runners.claude import _CATALOG_STALENESS_WARNED

    _CATALOG_STALENESS_WARNED.clear()
    state = ClaudeStreamState()
    state.factory._resume = ResumeToken(engine=ENGINE, value="sess-3")
    event = _decode_event(
        _make_system_init_event(
            "sess-3", mcp_servers=[{"name": "pal", "status": "error"}]
        )
    )
    with capture_logs() as logs:
        translate_claude_event(
            event, title="claude", state=state, factory=state.factory
        )
        translate_claude_event(
            event, title="claude", state=state, factory=state.factory
        )

    matches = [r for r in logs if r.get("event") == "catalog_staleness.detected"]
    assert len(matches) == 1


def test_catalog_staleness_disabled_emits_no_warning() -> None:
    """detect_catalog_staleness=False suppresses the warning entirely."""
    from structlog.testing import capture_logs

    state = ClaudeStreamState()
    state.detect_catalog_staleness = False
    state.factory._resume = ResumeToken(engine=ENGINE, value="sess-4")
    event = _decode_event(
        _make_system_init_event(
            "sess-4", mcp_servers=[{"name": "pal", "status": "failed"}]
        )
    )
    with capture_logs() as logs:
        translate_claude_event(
            event, title="claude", state=state, factory=state.factory
        )

    assert [r for r in logs if r.get("event") == "catalog_staleness.detected"] == []
    # Snapshot still captured — it's free and future-useful
    assert state.initial_mcp_servers == [{"name": "pal", "status": "failed"}]


def test_tool_result_queues_mcp_status_when_notify_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With notify_catalog_refresh on, each tool_result batch queues one request
    once the per-session debounce window has elapsed (#497)."""
    state = ClaudeStreamState()
    state.notify_catalog_refresh = True
    state.factory._resume = ResumeToken(engine=ENGINE, value="sess-5")

    # Drive monotonic time deterministically to skip past the 5s debounce.
    fake_now = [1000.0]
    monkeypatch.setattr(claude_runner.time, "monotonic", lambda: fake_now[0])

    translate_claude_event(
        _decode_event(_make_tool_result_event("toolu_1")),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert len(state.pending_catalog_refresh_ids) == 1
    assert state.pending_catalog_refresh_ids[0].startswith("ut_catalog_refresh_sess-5_")

    fake_now[0] += state.catalog_refresh_min_interval_s + 0.1
    translate_claude_event(
        _decode_event(_make_tool_result_event("toolu_2")),
        title="claude",
        state=state,
        factory=state.factory,
    )
    # Second batch queues a second distinct ID after debounce elapses
    assert len(state.pending_catalog_refresh_ids) == 2
    assert state.pending_catalog_refresh_ids[0] != state.pending_catalog_refresh_ids[1]


def test_tool_result_debounces_back_to_back_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#497: rapid-fire tool_results within the debounce window yield ONE refresh.

    Reproduces the conditions of the 'scout' storm (count=183) — without the
    debounce, every tool_result batch queues a fresh request. With it, only
    the first batch in each interval window fires.
    """
    state = ClaudeStreamState()
    state.notify_catalog_refresh = True
    state.catalog_refresh_min_interval_s = 5.0
    state.factory._resume = ResumeToken(engine=ENGINE, value="sess-debounce")

    fake_now = [2000.0]
    monkeypatch.setattr(claude_runner.time, "monotonic", lambda: fake_now[0])

    # Fire 10 tool_result batches 100 ms apart — all within the 5 s window.
    for i in range(10):
        translate_claude_event(
            _decode_event(_make_tool_result_event(f"toolu_burst_{i}")),
            title="claude",
            state=state,
            factory=state.factory,
        )
        fake_now[0] += 0.1

    assert len(state.pending_catalog_refresh_ids) == 1, (
        f"Expected 1 refresh queued under debounce, got "
        f"{len(state.pending_catalog_refresh_ids)} — debounce broken"
    )
    first_ts = state.last_catalog_refresh_queued_at
    assert first_ts == 2000.0

    # Advance past the window — the next tool_result fires a second refresh.
    fake_now[0] = 2000.0 + 5.0 + 0.05
    translate_claude_event(
        _decode_event(_make_tool_result_event("toolu_after_window")),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert len(state.pending_catalog_refresh_ids) == 2
    assert state.last_catalog_refresh_queued_at == 2005.05


def test_tool_result_debounce_disabled_with_zero_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#497: catalog_refresh_min_interval_s = 0 restores pre-debounce behaviour."""
    state = ClaudeStreamState()
    state.notify_catalog_refresh = True
    state.catalog_refresh_min_interval_s = 0.0
    state.factory._resume = ResumeToken(engine=ENGINE, value="sess-no-debounce")

    fake_now = [3000.0]
    monkeypatch.setattr(claude_runner.time, "monotonic", lambda: fake_now[0])

    for i in range(5):
        translate_claude_event(
            _decode_event(_make_tool_result_event(f"toolu_z_{i}")),
            title="claude",
            state=state,
            factory=state.factory,
        )
        fake_now[0] += 0.01

    assert len(state.pending_catalog_refresh_ids) == 5


def test_tool_result_does_not_queue_when_notify_disabled() -> None:
    """Default notify_catalog_refresh=False produces no queued requests."""
    state = ClaudeStreamState()
    state.factory._resume = ResumeToken(engine=ENGINE, value="sess-6")

    translate_claude_event(
        _decode_event(_make_tool_result_event("toolu_1")),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.pending_catalog_refresh_ids == []


def test_tool_result_without_resume_skips_queue() -> None:
    """Factory with no resume → no request_id can be minted → queue stays empty."""
    state = ClaudeStreamState()
    state.notify_catalog_refresh = True
    # factory.resume deliberately None — defensive: tool_result before init

    translate_claude_event(
        _decode_event(_make_tool_result_event("toolu_1")),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.pending_catalog_refresh_ids == []


@pytest.mark.anyio
async def test_drain_catalog_refresh_sends_mcp_status_jsonl() -> None:
    """_drain_catalog_refresh serialises one control_request per queued ID."""

    class _FakeStdin:
        def __init__(self) -> None:
            self.sent: list[bytes] = []

        async def send(self, payload: bytes) -> None:
            self.sent.append(payload)

    runner = ClaudeRunner(claude_cmd="claude")
    state = ClaudeStreamState()
    state.pending_catalog_refresh_ids = [
        "ut_catalog_refresh_s_1",
        "ut_catalog_refresh_s_2",
    ]

    fake_stdin = _FakeStdin()
    await runner._drain_catalog_refresh(state, stdin=fake_stdin)

    assert len(fake_stdin.sent) == 2
    for payload in fake_stdin.sent:
        msg = json.loads(payload.decode().rstrip("\n"))
        assert msg["type"] == "control_request"
        assert msg["request"]["subtype"] == "mcp_status"
        assert msg["request_id"].startswith("ut_catalog_refresh_")
    # Queue is cleared after drain
    assert state.pending_catalog_refresh_ids == []


@pytest.mark.anyio
async def test_drain_catalog_refresh_no_op_when_queue_empty() -> None:
    """Empty queue → no stdin writes, no log calls."""

    class _FakeStdin:
        def __init__(self) -> None:
            self.send_count = 0

        async def send(self, payload: bytes) -> None:
            self.send_count += 1

    runner = ClaudeRunner(claude_cmd="claude")
    state = ClaudeStreamState()
    fake_stdin = _FakeStdin()
    await runner._drain_catalog_refresh(state, stdin=fake_stdin)
    assert fake_stdin.send_count == 0


@pytest.mark.anyio
async def test_drain_catalog_refresh_handles_closed_pipe() -> None:
    """Closed stdin logs a warning and clears the queue instead of crashing."""

    class _ClosedStdin:
        async def send(self, payload: bytes) -> None:
            raise anyio.ClosedResourceError()

    runner = ClaudeRunner(claude_cmd="claude")
    state = ClaudeStreamState()
    state.pending_catalog_refresh_ids = ["ut_catalog_refresh_s_1"]

    await runner._drain_catalog_refresh(state, stdin=_ClosedStdin())
    # Queue cleared (drain doesn't retry); no exception propagates
    assert state.pending_catalog_refresh_ids == []


def test_new_state_propagates_watchdog_settings(monkeypatch) -> None:
    """ClaudeRunner.new_state pulls catalog settings from WatchdogSettings."""
    from untether import settings as settings_module
    from untether.settings import WatchdogSettings

    class _Fake:
        watchdog = WatchdogSettings(
            detect_catalog_staleness=False,
            notify_catalog_refresh=True,
        )

    monkeypatch.setattr(
        settings_module,
        "load_settings_if_exists",
        lambda: (_Fake(), Path("untether.toml")),
    )
    monkeypatch.setattr(
        claude_runner,
        "load_settings_if_exists",
        lambda: (_Fake(), Path("untether.toml")),
    )

    runner = ClaudeRunner(claude_cmd="claude")
    state = runner.new_state("prompt", None)
    assert state.detect_catalog_staleness is False
    assert state.notify_catalog_refresh is True


def test_claude_resume_format_and_extract() -> None:
    runner = ClaudeRunner(claude_cmd="claude")
    token = ResumeToken(engine=ENGINE, value="sid")

    assert runner.format_resume(token) == "`claude --resume sid`"
    assert runner.extract_resume("`claude --resume sid`") == token
    assert runner.extract_resume("claude -r other") == ResumeToken(
        engine=ENGINE, value="other"
    )
    assert runner.extract_resume("`codex resume sid`") is None


def test_build_runner_uses_shutil_which(monkeypatch) -> None:
    expected = r"C:\Tools\claude.cmd"
    called: dict[str, str] = {}

    def fake_which(name: str) -> str | None:
        called["name"] = name
        return expected

    monkeypatch.setattr(claude_runner.shutil, "which", fake_which)
    runner = cast(ClaudeRunner, claude_runner.build_runner({}, Path("untether.toml")))

    assert called["name"] == "claude"
    assert runner.claude_cmd == expected


def test_translate_success_fixture() -> None:
    state = ClaudeStreamState()
    events: list = []
    for event in _load_fixture(
        "claude_stream_json_session.jsonl",
        session_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
    ):
        events.extend(
            translate_claude_event(
                event,
                title="claude",
                state=state,
                factory=state.factory,
            )
        )

    assert isinstance(events[0], StartedEvent)
    started = next(evt for evt in events if isinstance(evt, StartedEvent))

    action_events = [evt for evt in events if isinstance(evt, ActionEvent)]
    assert len(action_events) == 4

    started_actions = {
        (evt.action.id, evt.phase): evt
        for evt in action_events
        if evt.phase == "started"
    }
    assert (
        started_actions[("toolu_01BASH_LS_EXAMPLE", "started")].action.kind == "command"
    )
    write_action = started_actions[("toolu_02", "started")].action
    assert write_action.kind == "file_change"
    assert write_action.detail["changes"][0]["path"] == "notes.md"

    completed_actions = {
        (evt.action.id, evt.phase): evt
        for evt in action_events
        if evt.phase == "completed"
    }
    assert completed_actions[("toolu_01BASH_LS_EXAMPLE", "completed")].ok is True
    assert completed_actions[("toolu_02", "completed")].ok is True

    completed = next(evt for evt in events if isinstance(evt, CompletedEvent))
    assert events[-1] == completed
    assert completed.ok is True
    assert completed.resume == started.resume
    assert completed.answer == "I see README.md, pyproject.toml, and src/."


def test_translate_error_fixture_permission_denials() -> None:
    state = ClaudeStreamState()
    events: list = []
    for event in _load_fixture(
        "claude_stream_json_session.jsonl",
        session_id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
    ):
        events.extend(
            translate_claude_event(
                event,
                title="claude",
                state=state,
                factory=state.factory,
            )
        )

    started = next(evt for evt in events if isinstance(evt, StartedEvent))
    completed = next(evt for evt in events if isinstance(evt, CompletedEvent))
    assert completed.ok is False
    assert completed.error is not None
    assert "Claude Code run failed" in completed.error
    assert completed.resume == started.resume


def test_tool_results_pop_pending_actions() -> None:
    state = ClaudeStreamState()

    tool_use_event = {
        "type": "assistant",
        "message": {
            "id": "msg_1",
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "Bash",
                    "input": {"command": "echo hi"},
                }
            ],
        },
    }
    tool_result_event = {
        "type": "user",
        "message": {
            "id": "msg_2",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_1",
                    "content": "ok",
                    "is_error": False,
                }
            ],
        },
    }

    translate_claude_event(
        _decode_event(tool_use_event),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert "toolu_1" in state.pending_actions

    translate_claude_event(
        _decode_event(tool_result_event),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert not state.pending_actions


def test_translate_rate_limit_event_surfaces_as_action() -> None:
    """#349: rate_limit_event JSONL translates to a visible action event.

    Previously this event fell through to the empty-list default, so the user
    saw silent inactivity on Telegram while Claude Code waited for the
    Anthropic API to unthrottle. Now it renders as a progress note with a
    ⏳ prefix and the retry-after hint.
    """
    state = ClaudeStreamState()
    event = {
        "type": "rate_limit_event",
        "rate_limit_info": {
            "tokens_limit": 1_000_000,
            "tokens_remaining": 0,
            "retry_after_ms": 47_000,
        },
    }
    events = translate_claude_event(
        _decode_event(event),
        title="claude",
        state=state,
        factory=state.factory,
    )
    # started + completed so the progress bar shows a finished note
    assert len(events) == 2
    assert all(isinstance(e, ActionEvent) for e in events)
    assert events[0].phase == "started"
    assert events[1].phase == "completed"
    assert events[0].action.kind == "note"
    assert "⏳" in events[0].action.title
    assert "retrying in 47s" in events[0].action.title
    assert events[1].ok is True
    assert events[1].level == "info"
    # Cumulative counter feeds the future footer annotation / /stats surface
    assert state.rate_limit_count == 1
    assert state.rate_limit_total_s == 47.0
    # Detail dict preserves the raw retry_after_ms for callers that want it
    assert events[0].action.detail.get("retry_after_ms") == 47_000
    assert events[0].action.detail.get("tokens_remaining") == 0


def test_translate_rate_limit_event_accumulates_across_throttles() -> None:
    """Multiple rate_limit_events in one session accumulate into a single total."""
    state = ClaudeStreamState()
    for retry_ms in (10_000, 30_000, 5_000):
        translate_claude_event(
            _decode_event(
                {
                    "type": "rate_limit_event",
                    "rate_limit_info": {"retry_after_ms": retry_ms},
                }
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
    assert state.rate_limit_count == 3
    assert state.rate_limit_total_s == 45.0


def test_translate_rate_limit_event_bare_event_does_not_latch() -> None:
    """#790 (retires #657's premise): a bare rate_limit_event carries no
    status and no timing, so it is NOT evidence of a throttle. #657 latched a
    60 s guess here — but "bare" was a schema-mismatch artefact (the real
    status snapshot decoded to all-None), so every healthy heartbeat faked a
    throttle and kept ``awaiting_rate_limit_retry()`` True for most of a
    long session, masking real hangs."""
    state = ClaudeStreamState()
    events = translate_claude_event(
        _decode_event({"type": "rate_limit_event"}),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert events == []
    assert state.rate_limit_count == 0
    assert state.rate_limit_total_s == 0.0
    assert state.rate_limit_wait_until == 0.0
    assert state.awaiting_rate_limit_retry() is False


def test_translate_rate_limit_event_derives_retry_after_from_reset_ts() -> None:
    """#518: when `retry_after_ms` is missing but `requests_reset` is present
    as an ISO timestamp, derive `retry_after_s` from the reset window. This
    is the subscription-cap pattern the rc13 audit observed — bare events
    that left users with no actionable wait time."""
    from datetime import datetime, timedelta

    state = ClaudeStreamState()
    # Reset 90 seconds from now
    reset_ts = (datetime.now(UTC) + timedelta(seconds=90)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    events = translate_claude_event(
        _decode_event(
            {
                "type": "rate_limit_event",
                "rate_limit_info": {"requests_reset": reset_ts},
            }
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert len(events) == 2
    # Should now show "retrying in Ns" (not the generic "waiting to retry"),
    # and cumulative should accumulate the derived seconds.
    assert "retrying in" in events[0].action.title
    assert state.rate_limit_count == 1
    # Allow ±2s wiggle for clock drift between the test's setup and translate
    assert 88 <= state.rate_limit_total_s <= 92, (
        f"Expected ~90s cumulative, got {state.rate_limit_total_s}"
    )


def test_translate_rate_limit_event_prefers_earlier_reset_when_both_present() -> None:
    """#518: when both `requests_reset` and `tokens_reset` are present, derive
    from the EARLIER of the two — the rate limit lifts as soon as either
    budget refills."""
    from datetime import datetime, timedelta

    state = ClaudeStreamState()
    now = datetime.now(UTC)
    earlier = (now + timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    later = (now + timedelta(seconds=600)).strftime("%Y-%m-%dT%H:%M:%SZ")
    events = translate_claude_event(
        _decode_event(
            {
                "type": "rate_limit_event",
                "rate_limit_info": {
                    "requests_reset": later,
                    "tokens_reset": earlier,
                },
            }
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert len(events) == 2
    # Should pick ~30s, not ~600s
    assert 28 <= state.rate_limit_total_s <= 32, (
        f"Expected ~30s (earlier reset), got {state.rate_limit_total_s}"
    )


def test_translate_rate_limit_event_retry_after_ms_takes_precedence() -> None:
    """#518: explicit `retry_after_ms` is preferred over derived reset_ts so we
    don't double-account or override the upstream value."""
    from datetime import datetime, timedelta

    state = ClaudeStreamState()
    # retry_after_ms says 10s, reset_ts says 60s — we should use 10s
    later = (datetime.now(UTC) + timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
    events = translate_claude_event(
        _decode_event(
            {
                "type": "rate_limit_event",
                "rate_limit_info": {
                    "retry_after_ms": 10_000,
                    "requests_reset": later,
                },
            }
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert len(events) == 2
    assert state.rate_limit_total_s == 10.0


def test_translate_rate_limit_event_handles_unparseable_reset_ts() -> None:
    """#518/#790: garbage `requests_reset` is silently ignored. With no
    status and no parseable timing left, the event is bare — no latch, no
    note (it used to fall through to #657's 60 s guess)."""
    state = ClaudeStreamState()
    events = translate_claude_event(
        _decode_event(
            {
                "type": "rate_limit_event",
                "rate_limit_info": {"requests_reset": "not-a-timestamp"},
            }
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert events == []
    assert state.rate_limit_total_s == 0.0
    assert state.awaiting_rate_limit_retry() is False


# ---------------------------------------------------------------------------
# #790 — the real rate_limit_event is a quota-status snapshot
# ---------------------------------------------------------------------------


def _real_rate_limit_event(**info_overrides) -> dict:
    """The payload captured on CLI 2.1.283 (status=allowed heartbeat), with
    per-test overrides applied to ``rate_limit_info``. ``None`` removes a key."""
    info: dict = {
        "status": "allowed",
        "resetsAt": 1790578200,
        "rateLimitType": "five_hour",
        "overageStatus": "rejected",
        "overageDisabledReason": "out_of_credits",
        "isUsingOverage": False,
        "unifiedWindows": {
            "five_hour": {"utilization": 0.09, "resetsAt": 1790578200},
            "seven_day": {"utilization": 0.15, "resetsAt": 1791036000},
        },
    }
    for key, value in info_overrides.items():
        if value is None:
            info.pop(key, None)
        else:
            info[key] = value
    return {"type": "rate_limit_event", "rate_limit_info": info}


def _translate(state: ClaudeStreamState, payload: dict) -> list:
    return translate_claude_event(
        _decode_event(payload),
        title="claude",
        state=state,
        factory=state.factory,
    )


def test_real_allowed_heartbeat_is_snapshot_only() -> None:
    """#790 core regression: the captured `allowed` heartbeat must not show a
    note, latch a wait, or accrue throttle time — at 9 % of the 5 h window
    nothing is limited."""
    state = ClaudeStreamState()
    for _ in range(3):
        assert _translate(state, _real_rate_limit_event()) == []
    assert state.rate_limit_count == 0
    assert state.rate_limit_total_s == 0.0
    assert state.rate_limit_wait_until == 0.0
    assert state.awaiting_rate_limit_retry() is False
    # The snapshot is stashed for the footer / #692 work.
    windows = state.rate_limit_windows
    assert windows["five_hour"] == {"utilization": 0.09, "resets_at": 1790578200}
    assert windows["seven_day"] == {"utilization": 0.15, "resets_at": 1791036000}
    assert state.rate_limit_status == "allowed"


def test_rejected_latches_until_resets_at() -> None:
    """#790: a `rejected` snapshot latches until the stream's own resetsAt —
    the honest wait, not a 60 s guess."""
    import time

    state = ClaudeStreamState()
    resets_at = int(time.time()) + 1800
    events = _translate(
        state, _real_rate_limit_event(status="rejected", resetsAt=resets_at)
    )
    assert len(events) == 2
    title = events[0].action.title
    assert title.startswith("⏳ Rate limited until ")
    assert "(~30 min)" in title
    assert events[0].action.kind == "note"
    assert state.rate_limit_count == 1
    assert state.awaiting_rate_limit_retry() is True
    remaining = state.rate_limit_wait_until - time.monotonic()
    assert 1790 <= remaining <= 1800
    assert 1790 <= state.rate_limit_total_s <= 1800


def test_rejected_repeats_accumulate_extension_only_and_update_in_place() -> None:
    """#790 (mirrors #692): repeated `rejected` snapshots for the same window
    share one deadline — cumulative time accrues only the extension, and the
    note updates in place instead of stacking a new line per event."""
    import time

    state = ClaudeStreamState()
    resets_at = int(time.time()) + 600
    first = _translate(
        state, _real_rate_limit_event(status="rejected", resetsAt=resets_at)
    )
    total_after_first = state.rate_limit_total_s
    second = _translate(
        state, _real_rate_limit_event(status="rejected", resetsAt=resets_at)
    )
    assert state.rate_limit_count == 2
    assert state.rate_limit_total_s - total_after_first < 2.0
    assert first[0].action.id == second[0].action.id


def test_rejected_while_using_overage_is_not_a_throttle() -> None:
    """Upstream: rejected + isUsingOverage means paid extra usage covers the
    overflow — nothing is cut off."""
    import time

    state = ClaudeStreamState()
    events = _translate(
        state,
        _real_rate_limit_event(
            status="rejected",
            resetsAt=int(time.time()) + 900,
            isUsingOverage=True,
            overageStatus="allowed",
        ),
    )
    assert events == []
    assert state.awaiting_rate_limit_retry() is False
    assert state.rate_limit_total_s == 0.0


def test_rejected_with_stale_resets_at_is_ignored() -> None:
    """Upstream treats a rejected snapshot whose resetsAt has passed as stale."""
    import time

    state = ClaudeStreamState()
    events = _translate(
        state,
        _real_rate_limit_event(status="rejected", resetsAt=int(time.time()) - 60),
    )
    assert events == []
    assert state.awaiting_rate_limit_retry() is False


def test_rejected_far_reset_clamps_latch_to_24h() -> None:
    """A seven_day rejection can be days away — the stall latch is clamped to
    24 h, but the title still tells the truth about the wait."""
    import time

    state = ClaudeStreamState()
    resets_at = int(time.time()) + 3 * 24 * 3600
    events = _translate(
        state,
        _real_rate_limit_event(
            status="rejected", resetsAt=resets_at, rateLimitType="seven_day"
        ),
    )
    assert len(events) == 2
    assert "~72h" in events[0].action.title
    remaining = state.rate_limit_wait_until - time.monotonic()
    assert remaining <= 24 * 3600 + 1


def test_rejected_credits_required_without_reset_shows_remedy(
    clean_action_latch, clean_reset_latch
) -> None:
    """#790 + #701: errorCode credits_required with no resetsAt is the
    action-required class — name the remedy, not a countdown, but still give
    the stall detector a deadline."""
    state = ClaudeStreamState()
    events = _translate(
        state,
        _real_rate_limit_event(
            status="rejected",
            resetsAt=None,
            errorCode="credits_required",
            unifiedWindows=None,
        ),
    )
    assert len(events) == 2
    title = events[0].action.title
    assert title.startswith("⛔ Model limit reached")
    # #922: Untether has no /usage-credits command — name what works here.
    assert "switch with /model or manage usage credits on claude.ai" in title
    assert "/usage-credits" not in title
    assert "retrying in" not in title
    assert state.awaiting_rate_limit_retry() is True


def test_rejected_without_reset_uses_result_error_latch(
    clean_action_latch, clean_reset_latch
) -> None:
    """#692 kept as the fallback tier: a rejected snapshot with no resetsAt
    uses the reset time harvested from an earlier result error."""
    import time as _time

    clean_reset_latch["default"] = (_time.monotonic() + 1800.0, "7:50pm (UTC)")
    state = ClaudeStreamState()
    events = _translate(
        state,
        _real_rate_limit_event(
            status="rejected",
            resetsAt=None,
            overageDisabledReason=None,
            unifiedWindows=None,
        ),
    )
    assert "Rate limited until 7:50pm (UTC)" in events[0].action.title


def test_stream_resets_at_beats_result_error_latch(
    clean_action_latch, clean_reset_latch
) -> None:
    """#790: the stream's own resetsAt is authoritative over the #692
    result-text parse."""
    import time as _time

    clean_reset_latch["default"] = (_time.monotonic() + 5 * 3600.0, "7:50pm (UTC)")
    state = ClaudeStreamState()
    events = _translate(
        state,
        _real_rate_limit_event(status="rejected", resetsAt=int(_time.time()) + 600),
    )
    title = events[0].action.title
    assert "7:50pm (UTC)" not in title
    assert "(~10 min)" in title
    assert state.rate_limit_wait_until - _time.monotonic() <= 601


def test_rejected_without_any_timing_uses_conservative_default(
    clean_action_latch, clean_reset_latch
) -> None:
    """A *confirmed* rejection with no reset time anywhere still needs a
    deadline for the stall detector; the copy flags it as an estimate."""
    from untether.runners.claude import DEFAULT_REJECTED_RATE_LIMIT_WAIT_S

    state = ClaudeStreamState()
    events = _translate(
        state,
        _real_rate_limit_event(
            status="rejected",
            resetsAt=None,
            overageDisabledReason=None,
            unifiedWindows=None,
        ),
    )
    assert "waiting to retry (~60s)" in events[0].action.title
    assert state.rate_limit_total_s == DEFAULT_REJECTED_RATE_LIMIT_WAIT_S
    assert state.awaiting_rate_limit_retry() is True


def test_allowed_warning_notes_once_per_window_without_latch() -> None:
    """#790: allowed_warning is a heads-up, not a throttle — one note per
    (window, reset), never a latch."""
    import time

    state = ClaudeStreamState()
    resets_at = int(time.time()) + 3600
    payload = _real_rate_limit_event(
        status="allowed_warning",
        resetsAt=resets_at,
        utilization=0.85,
        overageDisabledReason=None,
    )
    events = _translate(state, payload)
    assert len(events) == 2
    title = events[0].action.title
    assert title.startswith("⚠️ 5h limit 85% used")
    assert "resets" in title
    assert state.awaiting_rate_limit_retry() is False
    assert state.rate_limit_total_s == 0.0
    assert state.rate_limit_count == 0
    # Same window again: no second note.
    assert _translate(state, payload) == []


def test_868_rate_limit_warning_renders_without_tick() -> None:
    """#868: the #790 allowed_warning note reads as a warning, not a done step."""
    import time

    from untether.markdown import MarkdownFormatter, assemble_markdown_parts
    from untether.progress import ProgressTracker
    from untether.telegram.render import render_markdown

    state = ClaudeStreamState()
    payload = _real_rate_limit_event(
        status="allowed_warning",
        resetsAt=int(time.time()) + 3600,
        utilization=0.79,
        overageDisabledReason=None,
    )
    tracker = ProgressTracker(engine="claude")
    for evt in _translate(state, payload):
        tracker.note_event(evt)
    parts = MarkdownFormatter(max_actions=5).render_progress_parts(
        tracker.snapshot(), elapsed_s=1.0
    )
    text, _entities = render_markdown(assemble_markdown_parts(parts))
    assert any(line.startswith("⚠️ ") for line in text.splitlines())
    assert "✓ ⚠️" not in text


def test_allowed_warning_below_threshold_or_on_overage_is_silent() -> None:
    import time

    state = ClaudeStreamState()
    resets_at = int(time.time()) + 3600
    assert (
        _translate(
            state,
            _real_rate_limit_event(
                status="allowed_warning", resetsAt=resets_at, utilization=0.5
            ),
        )
        == []
    )
    assert (
        _translate(
            state,
            _real_rate_limit_event(
                status="allowed_warning",
                resetsAt=resets_at + 1,
                utilization=0.95,
                isUsingOverage=True,
            ),
        )
        == []
    )
    assert state.awaiting_rate_limit_retry() is False


def test_unknown_rate_limit_status_warns_once_without_latch(monkeypatch) -> None:
    from untether.runners import claude as claude_mod

    monkeypatch.setattr(claude_mod, "_UNKNOWN_RATE_LIMIT_STATUSES_LOGGED", set())
    state = ClaudeStreamState()
    with structlog.testing.capture_logs() as logs:
        for _ in range(3):
            assert _translate(state, _real_rate_limit_event(status="paused")) == []
    warnings = [
        entry
        for entry in logs
        if entry.get("event") == "claude.rate_limit_event.unknown_status"
    ]
    assert len(warnings) == 1
    assert warnings[0]["log_level"] == "warning"
    assert warnings[0]["status"] == "paused"
    assert state.awaiting_rate_limit_retry() is False


def test_status_rejected_with_legacy_retry_after_uses_it(
    clean_action_latch, clean_reset_latch
) -> None:
    """A rejected snapshot without resetsAt but with the legacy
    retry_after_ms keeps the #518 precise countdown."""
    state = ClaudeStreamState()
    events = _translate(
        state,
        _real_rate_limit_event(
            status="rejected", resetsAt=None, unifiedWindows=None, retry_after_ms=12_000
        ),
    )
    assert "retrying in 12s" in events[0].action.title
    assert state.rate_limit_total_s == 12.0


def test_translate_thinking_block() -> None:
    state = ClaudeStreamState()
    event = {
        "type": "assistant",
        "message": {
            "id": "msg_1",
            "content": [
                {
                    "type": "thinking",
                    "thinking": "Consider the options.",
                    "signature": "sig",
                }
            ],
        },
    }

    events = translate_claude_event(
        _decode_event(event),
        title="claude",
        state=state,
        factory=state.factory,
    )

    assert len(events) == 1
    assert isinstance(events[0], ActionEvent)
    assert events[0].phase == "completed"
    assert events[0].action.kind == "note"
    assert events[0].action.title == "Consider the options."
    assert events[0].ok is True


# ---------------------------------------------------------------------------
# #489 — server_tool_use + advisor_tool_result content blocks (regression)
# ---------------------------------------------------------------------------


def test_translate_server_tool_use_block() -> None:
    """server_tool_use shares the tool_use translation path: emits an
    action_started, populates state.pending_actions, and stamps
    state.last_tool_use_id. Regression for #489 — previously msgspec
    rejected the whole JSONL line and the event was silently dropped."""
    state = ClaudeStreamState()
    event = {
        "type": "assistant",
        "message": {
            "id": "msg_1",
            "content": [
                {
                    "type": "server_tool_use",
                    "id": "stu_01",
                    "name": "web_search",
                    "input": {"query": "untether telegram"},
                }
            ],
        },
    }

    events = translate_claude_event(
        _decode_event(event),
        title="claude",
        state=state,
        factory=state.factory,
    )

    assert len(events) == 1
    assert isinstance(events[0], ActionEvent)
    assert events[0].phase == "started"
    assert events[0].action.id == "stu_01"
    assert "stu_01" in state.pending_actions
    assert state.last_tool_use_id == "stu_01"


def test_translate_exitplanmode_records_plan_body_pending_approval() -> None:
    """#508 / #793 — the ExitPlanMode plan body is recorded against its
    control request so the final answer can re-emit it if the post-approval
    result is brief (the live research-task short-final-message bug). Until
    that request is approved it is NOT the approved plan: the tool_use alone
    never sets state.last_exitplanmode_plan (#793 showed denied plans as
    "📋 Plan (approved)"). Full decision matrix in
    tests/test_exitplanmode_plan_approval.py.
    """
    state = ClaudeStreamState()
    state.factory._resume = ResumeToken(engine="claude", value="sess-508")
    plan_body = (
        "Findings:\n"
        "- File X has bug Y at line 42\n"
        "- File Z is unaffected\n"
        "- Recommend fix A\n"
    )
    event = {
        "type": "assistant",
        "message": {
            "id": "msg_1",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_epm_1",
                    "name": "ExitPlanMode",
                    "input": {"plan": plan_body},
                }
            ],
        },
    }

    translate_claude_event(
        _decode_event(event),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.last_exitplanmode_plan is None  # not approved yet

    control = {
        "type": "control_request",
        "request_id": "req_epm_1",
        "request": {
            "subtype": "can_use_tool",
            "tool_name": "ExitPlanMode",
            "input": {"plan": plan_body},
        },
    }
    translate_claude_event(
        _decode_event(control),
        title="claude",
        state=state,
        factory=state.factory,
    )

    assert state.exitplanmode_plans == {"req_epm_1": plan_body}
    assert state.last_exitplanmode_plan is None


def test_translate_exitplanmode_ignores_empty_plan_body() -> None:
    """#508 — an empty/whitespace-only plan input can't replace a real
    approved value. (#793: the request is still recorded, with an empty
    input, because a plan file may supply the body at decision time.)"""
    from untether.runners.claude import _approve_exitplanmode_plan

    state = ClaudeStreamState()
    state.factory._resume = ResumeToken(engine="claude", value="sess-508")
    state.last_exitplanmode_plan = "earlier plan body"
    event = {
        "type": "control_request",
        "request_id": "req_epm_2",
        "request": {
            "subtype": "can_use_tool",
            "tool_name": "ExitPlanMode",
            "input": {"plan": "   "},
        },
    }

    translate_claude_event(
        _decode_event(event),
        title="claude",
        state=state,
        factory=state.factory,
    )

    assert state.exitplanmode_plans == {"req_epm_2": ""}
    _approve_exitplanmode_plan(state, "req_epm_2", session_id=None, source="test")
    assert state.last_exitplanmode_plan == "earlier plan body"


def test_translate_result_prepends_exitplanmode_plan_into_answer() -> None:
    """#510: the ExitPlanMode plan body re-emit happens HERE on the per-stream
    result path (claude.py), not in runner_bridge against the singleton
    runner.current_stream. Verifies the prepend uses state.last_exitplanmode_plan
    from the SAME state instance that received the result event.
    """
    state = ClaudeStreamState()
    state.factory._resume = ResumeToken(engine="claude", value="sess-510")
    state.last_exitplanmode_plan = "- Finding 1\n- Finding 2\n- Recommend X"
    short_post_approval_result = "Plan approved — see file."

    event = claude_schema.StreamResultMessage(
        subtype="success",
        duration_ms=100,
        duration_api_ms=50,
        is_error=False,
        num_turns=2,
        session_id="sess-510",
        result=short_post_approval_result,
    )
    events = translate_claude_event(
        event,
        title="claude",
        state=state,
        factory=state.factory,
    )
    completed = [evt for evt in events if isinstance(evt, CompletedEvent)]
    assert len(completed) == 1
    answer = completed[0].answer
    assert "📋 Plan (approved):" in answer
    assert "- Finding 1" in answer
    assert short_post_approval_result in answer
    # Plan body comes before the brief post-approval text
    assert answer.index("- Finding 1") < answer.index(short_post_approval_result)


def test_concurrent_states_do_not_leak_exitplanmode_plan_bodies() -> None:
    """#510 regression — the live bug. Two concurrent Claude sessions
    each had their own ClaudeStreamState. Previously the bridge read the
    plan body from ``runner.current_stream`` (a shared singleton on the
    runner), which was overwritten when either session re-entered
    run_impl. The fix routes the prepend through the per-stream
    translate path, so each state can ONLY ever read its own plan body.

    Models the production incident: chat A captured "PLAN — CHANNELO
    TUNNEL" on its state, chat B was completing a different task with
    its own short answer — chat B's CompletedEvent must NOT contain
    chat A's plan body.
    """
    state_a = ClaudeStreamState()
    state_a.factory._resume = ResumeToken(engine="claude", value="sess-A")
    state_a.last_exitplanmode_plan = "PLAN — CHANNELO TUNNEL secret content"

    state_b = ClaudeStreamState()
    state_b.factory._resume = ResumeToken(engine="claude", value="sess-B")
    # state_b has its own (smaller) plan body — different content
    state_b.last_exitplanmode_plan = "PLAN — legal-DB handover"

    # Session B completes with a brief post-approval result.
    event_b = claude_schema.StreamResultMessage(
        subtype="success",
        duration_ms=100,
        duration_api_ms=50,
        is_error=False,
        num_turns=2,
        session_id="sess-B",
        result="done",
    )
    events_b = translate_claude_event(
        event_b,
        title="claude",
        state=state_b,
        factory=state_b.factory,
    )
    completed_b = next(evt for evt in events_b if isinstance(evt, CompletedEvent))

    # Session B's answer must only contain its own plan body.
    assert "PLAN — legal-DB handover" in completed_b.answer
    assert "CHANNELO TUNNEL" not in completed_b.answer
    assert "secret content" not in completed_b.answer


def test_translate_result_error_does_not_prepend_plan(monkeypatch) -> None:
    """#510: only the OK path prepends. Errored result paths flow into
    _extract_error and must not also receive a plan-body prepend.
    """
    state = ClaudeStreamState()
    state.factory._resume = ResumeToken(engine="claude", value="sess-510-err")
    state.last_exitplanmode_plan = "- Should not appear"

    event = claude_schema.StreamResultMessage(
        subtype="error_during_execution",
        duration_ms=100,
        duration_api_ms=50,
        is_error=True,
        num_turns=1,
        session_id="sess-510-err",
    )
    events = translate_claude_event(
        event,
        title="claude",
        state=state,
        factory=state.factory,
    )
    completed = next(evt for evt in events if isinstance(evt, CompletedEvent))
    assert "📋 Plan (approved):" not in (completed.answer or "")
    assert "- Should not appear" not in (completed.answer or "")


def test_translate_result_skips_prepend_when_answer_substantive() -> None:
    """#515: when the post-approval text is already a substantive
    CLI-style summary (≥ ``_PREPEND_LENGTH_GATE`` chars), Layer E must
    NOT prepend the plan body. Without this gate the rc11/rc12 fix
    concatenated plan body + paraphrased summary on every well-behaved
    run, producing 25k-42k char Telegram finals on staging.
    """
    from untether.runners.claude import _PREPEND_LENGTH_GATE

    state = ClaudeStreamState()
    state.factory._resume = ResumeToken(engine="claude", value="sess-515")
    state.last_exitplanmode_plan = "- Plan finding 1\n- Plan finding 2"

    # A real CLI-style summary, just above the gate. Claude paraphrases
    # rather than literal-copies, so the substring check would fail —
    # the length gate is what stops the double-ship.
    summary = (
        "Investigation complete. Here is what I found:\n\n"
        "- Module X had a regression introduced in commit abc123\n"
        "- The root cause was a missing null guard in the parser\n"
        "- Rolled back the change and added a regression test\n"
        "- Next step: backfill the affected rows on Monday morning\n\n"
        "Decisions made: kept the legacy code path for one more release cycle\n"
        "to give downstream consumers time to migrate; full removal scheduled\n"
        "for the next minor version once telemetry confirms zero active\n"
        "callers. Telegram message size budget respected (under 1500 chars).\n\n"
        "Next steps: open a follow-up issue to track the backfill timeline,\n"
        "send a heads-up in the team channel about the rollback, and re-run\n"
        "the daily-audit cron tomorrow morning to confirm the regression has\n"
        "cleared the verification window before closing this thread.\n"
    )
    assert len(summary) >= _PREPEND_LENGTH_GATE

    event = claude_schema.StreamResultMessage(
        subtype="success",
        duration_ms=100,
        duration_api_ms=50,
        is_error=False,
        num_turns=2,
        session_id="sess-515",
        result=summary,
    )
    events = translate_claude_event(
        event,
        title="claude",
        state=state,
        factory=state.factory,
    )
    completed = next(evt for evt in events if isinstance(evt, CompletedEvent))
    assert completed.answer == summary
    assert "📋 Plan (approved):" not in completed.answer


def test_translate_result_caps_long_plan_body_when_prepending() -> None:
    """#515: when Layer E does fire (short post-approval answer), an
    over-long captured plan body must be truncated to
    ``_PREPEND_BODY_CAP`` chars + a truncation marker. Without this cap
    a 30k-char plan body still ships a 30k-char Telegram final even
    after the length gate is added.
    """
    from untether.runners.claude import _PREPEND_BODY_CAP

    state = ClaudeStreamState()
    state.factory._resume = ResumeToken(engine="claude", value="sess-515-cap")
    state.last_exitplanmode_plan = "x" * (_PREPEND_BODY_CAP + 2000)

    event = claude_schema.StreamResultMessage(
        subtype="success",
        duration_ms=100,
        duration_api_ms=50,
        is_error=False,
        num_turns=2,
        session_id="sess-515-cap",
        result="ok",
    )
    events = translate_claude_event(
        event,
        title="claude",
        state=state,
        factory=state.factory,
    )
    completed = next(evt for evt in events if isinstance(evt, CompletedEvent))
    assert "📋 Plan (approved):" in completed.answer
    assert "plan truncated" in completed.answer
    # Final answer should not contain the full 3500-char plan body.
    assert "x" * (_PREPEND_BODY_CAP + 100) not in completed.answer


def test_translate_advisor_tool_result_block() -> None:
    """advisor_tool_result shares the tool_result translation path: emits an
    action_completed and pops the matching entry from state.pending_actions.
    Regression for #489."""
    state = ClaudeStreamState()
    # Inject a pending action keyed on the tool_use_id (mirrors what would
    # have been registered by the prior server_tool_use / tool_use call).
    from untether.model import Action

    state.pending_actions["adv_01"] = Action(
        id="adv_01",
        kind="tool",
        title="advisor",
        detail={},
    )

    event = {
        "type": "user",
        "message": {
            "id": "msg_r",
            "content": [
                {
                    "type": "advisor_tool_result",
                    "tool_use_id": "adv_01",
                    "content": "Reviewer said: looks good.",
                    "is_error": False,
                }
            ],
        },
    }

    events = translate_claude_event(
        _decode_event(event),
        title="claude",
        state=state,
        factory=state.factory,
    )

    assert any(
        isinstance(e, ActionEvent)
        and e.phase == "completed"
        and e.action.id == "adv_01"
        for e in events
    )
    assert "adv_01" not in state.pending_actions


@pytest.mark.anyio
async def test_run_serializes_same_session() -> None:
    runner = ClaudeRunner(claude_cmd="claude")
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
                resume=ResumeToken(engine=ENGINE, value="sid"),
                ok=True,
                answer="ok",
            )
        finally:
            in_flight -= 1

    runner.run_impl = run_stub  # type: ignore[assignment]

    async def drain(prompt: str, resume: ResumeToken | None) -> None:
        async for _event in runner.run(prompt, resume):
            pass

    token = ResumeToken(engine=ENGINE, value="sid")
    async with anyio.create_task_group() as tg:
        tg.start_soon(drain, "a", token)
        tg.start_soon(drain, "b", token)
        await anyio.lowlevel.checkpoint()
        gate.set()
    assert max_in_flight == 1


@pytest.mark.anyio
async def test_run_serializes_new_session_after_session_is_known(
    tmp_path, monkeypatch
) -> None:
    gate_path = tmp_path / "gate"
    resume_marker = tmp_path / "resume_started"
    session_id = "session_01"

    claude_path = tmp_path / "claude"
    claude_path.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "import os\n"
        "import sys\n"
        "import time\n"
        "\n"
        "gate = os.environ['CLAUDE_TEST_GATE']\n"
        "resume_marker = os.environ['CLAUDE_TEST_RESUME_MARKER']\n"
        "session_id = os.environ['CLAUDE_TEST_SESSION_ID']\n"
        "\n"
        "init = {\n"
        "    'type': 'system',\n"
        "    'subtype': 'init',\n"
        "    'uuid': 'uuid',\n"
        "    'session_id': session_id,\n"
        "    'apiKeySource': 'env',\n"
        "    'cwd': '.',\n"
        "    'tools': [],\n"
        "    'mcp_servers': [],\n"
        "    'model': 'claude',\n"
        "    'permissionMode': 'default',\n"
        "    'slash_commands': [],\n"
        "    'output_style': 'default',\n"
        "}\n"
        "\n"
        "args = sys.argv[1:]\n"
        "if any(a.startswith('--resume=') for a in args):\n"
        "    print(json.dumps(init), flush=True)\n"
        "    with open(resume_marker, 'w', encoding='utf-8') as f:\n"
        "        f.write('started')\n"
        "        f.flush()\n"
        "    sys.exit(0)\n"
        "\n"
        "print(json.dumps(init), flush=True)\n"
        "while not os.path.exists(gate):\n"
        "    time.sleep(0.001)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    claude_path.chmod(0o755)

    monkeypatch.setenv("CLAUDE_TEST_GATE", str(gate_path))
    monkeypatch.setenv("CLAUDE_TEST_RESUME_MARKER", str(resume_marker))
    monkeypatch.setenv("CLAUDE_TEST_SESSION_ID", session_id)

    runner = ClaudeRunner(claude_cmd=str(claude_path))

    session_started = anyio.Event()
    resume_value: str | None = None
    new_done = anyio.Event()

    async def run_new() -> None:
        nonlocal resume_value
        async for event in runner.run("hello", None):
            if isinstance(event, StartedEvent):
                resume_value = event.resume.value
                session_started.set()
        new_done.set()

    async def run_resume() -> None:
        assert resume_value is not None
        async for _event in runner.run(
            "resume", ResumeToken(engine=ENGINE, value=resume_value)
        ):
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(run_new)
        await session_started.wait()

        tg.start_soon(run_resume)
        await anyio.sleep(0.01)

        assert not resume_marker.exists()

        gate_path.write_text("go", encoding="utf-8")
        await new_done.wait()

        with anyio.fail_after(2):
            while not resume_marker.exists():
                await anyio.sleep(0.001)


@pytest.mark.anyio
async def test_run_strips_anthropic_api_key_by_default(tmp_path, monkeypatch) -> None:
    claude_path = tmp_path / "claude"
    claude_path.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "import os\n"
        "\n"
        "session_id = 'session_01'\n"
        "status = 'set' if os.environ.get('ANTHROPIC_API_KEY') else 'unset'\n"
        "init = {\n"
        "    'type': 'system',\n"
        "    'subtype': 'init',\n"
        "    'uuid': 'uuid',\n"
        "    'session_id': session_id,\n"
        "    'apiKeySource': 'env',\n"
        "    'cwd': '.',\n"
        "    'tools': [],\n"
        "    'mcp_servers': [],\n"
        "    'model': 'claude',\n"
        "    'permissionMode': 'default',\n"
        "    'slash_commands': [],\n"
        "    'output_style': 'default',\n"
        "}\n"
        "print(json.dumps(init), flush=True)\n"
        "result = {\n"
        "    'type': 'result',\n"
        "    'subtype': 'success',\n"
        "    'uuid': 'uuid',\n"
        "    'session_id': session_id,\n"
        "    'duration_ms': 0,\n"
        "    'duration_api_ms': 0,\n"
        "    'is_error': False,\n"
        "    'num_turns': 1,\n"
        "    'result': f'api={status}',\n"
        "    'total_cost_usd': 0.0,\n"
        "    'usage': {'input_tokens': 0, 'output_tokens': 0},\n"
        "    'modelUsage': {},\n"
        "    'permission_denials': [],\n"
        "}\n"
        "print(json.dumps(result), flush=True)\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )
    claude_path.chmod(0o755)

    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")

    runner = ClaudeRunner(claude_cmd=str(claude_path))
    answer: str | None = None
    async for event in runner.run("hello", None):
        if isinstance(event, CompletedEvent):
            answer = event.answer
    assert answer == "api=unset"

    runner_api = ClaudeRunner(claude_cmd=str(claude_path), use_api_billing=True)
    answer = None
    async for event in runner_api.run("hello", None):
        if isinstance(event, CompletedEvent):
            answer = event.answer
    assert answer == "api=set"


def test_env_drops_inherited_child_session_and_entrypoint(monkeypatch) -> None:
    """#1124: started from a Claude Code shell, Untether must not hand the
    parent's CLAUDE_CODE_CHILD_SESSION / CLAUDE_CODE_ENTRYPOINT to its own
    spawn (both pass the `CLAUDE_CODE_` prefix allowlist)."""
    monkeypatch.setenv("CLAUDE_CODE_CHILD_SESSION", "1")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-vscode")
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
    for runner in (
        ClaudeRunner(claude_cmd="claude"),
        ClaudeRunner(claude_cmd="claude", use_api_billing=True),
    ):
        env = runner.env(state=None)
        assert env is not None
        assert "CLAUDE_CODE_CHILD_SESSION" not in env
        assert "CLAUDE_CODE_ENTRYPOINT" not in env
        # The prefix allowlist itself still works.
        assert env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"


def test_build_runner_fallback_model(monkeypatch) -> None:
    """#1124: `[claude] fallback_model` is read, validated like `model`, and
    makes a `--fallback-model` in extra_args a conflict."""
    from untether.config import ConfigError

    monkeypatch.setattr(claude_runner.shutil, "which", lambda _n: "claude")
    path = Path("untether.toml")

    def build(cfg: dict) -> ClaudeRunner:
        return cast(ClaudeRunner, claude_runner.build_runner(cfg, path))

    assert build({}).fallback_model is None
    assert build({"fallback_model": ""}).fallback_model is None
    assert build({"fallback_model": "sonnet,opus"}).fallback_model == "sonnet,opus"
    for bad in ("--version", "son net", ["sonnet"], 3):
        with pytest.raises(ConfigError, match=r"claude\.fallback_model"):
            build({"fallback_model": bad})
    # Without the key, extra_args may still pass it (existing configs).
    assert build({"extra_args": ["--fallback-model", "sonnet"]}).extra_args
    for spelling in (["--fallback-model", "opus"], ["--fallback-model=opus"]):
        with pytest.raises(ConfigError, match="--fallback-model"):
            build({"fallback_model": "sonnet", "extra_args": spelling})


def test_env_sets_untether_session() -> None:
    """env() sets UNTETHER_SESSION=1 for Claude Code hook detection."""
    runner = ClaudeRunner(claude_cmd="claude")
    env = runner.env(state=None)
    assert env is not None
    assert env["UNTETHER_SESSION"] == "1"

    # Also set when using API billing
    runner_api = ClaudeRunner(claude_cmd="claude", use_api_billing=True)
    env_api = runner_api.env(state=None)
    assert env_api is not None
    assert env_api["UNTETHER_SESSION"] == "1"


def test_env_stream_idle_timeout_default_is_300s(monkeypatch) -> None:
    """#342: the default CLAUDE_STREAM_IDLE_TIMEOUT_MS must be 300000ms (5 min).

    60000ms (the value shipped in #322 / PR #323) tripped the upstream
    stream watchdog mid-reasoning on opus/max runs, aborting the run with
    "API Error: Stream idle timeout". 300000ms matches the undici idle-body
    timeout that motivated #322 and Untether's own
    stuck_after_tool_result_timeout default, so legitimate long-thinking
    windows no longer false-positive.
    """
    # Clear any shell-set value so we measure setdefault behaviour.
    monkeypatch.delenv("CLAUDE_STREAM_IDLE_TIMEOUT_MS", raising=False)
    runner = ClaudeRunner(claude_cmd="claude")
    env = runner.env(state=None)
    assert env is not None
    assert env["CLAUDE_STREAM_IDLE_TIMEOUT_MS"] == "300000"
    # Watchdog stays on; only the idle threshold changed.
    assert env["CLAUDE_ENABLE_STREAM_WATCHDOG"] == "1"


def test_env_stream_idle_timeout_user_override_wins(monkeypatch) -> None:
    """Shell-set CLAUDE_STREAM_IDLE_TIMEOUT_MS wins over the Untether default."""
    monkeypatch.setenv("CLAUDE_STREAM_IDLE_TIMEOUT_MS", "600000")
    runner = ClaudeRunner(claude_cmd="claude")
    env = runner.env(state=None)
    assert env is not None
    assert env["CLAUDE_STREAM_IDLE_TIMEOUT_MS"] == "600000"


def test_rate_limit_event_decodes_correctly() -> None:
    """rate_limit_event decodes to StreamRateLimitMessage.

    Translation behaviour is covered in detail by
    test_translate_rate_limit_event_* — this test only locks in the
    msgspec schema tag mapping. Prior to #349 this function also
    asserted that translation returned an empty list; that behaviour
    was a UX bug (silent API-wait) and has been replaced with a
    visible ⏳ action note.
    """
    event = _decode_event({"type": "rate_limit_event"})
    assert isinstance(event, claude_schema.StreamRateLimitMessage)


# ===========================================================================
# _extract_error enrichment
# ===========================================================================


def test_extract_error_includes_diagnostic_context() -> None:
    """_extract_error builds multi-line diagnostic with session, turns, cost."""
    from untether.runners.claude import _extract_error

    event = claude_schema.StreamResultMessage(
        subtype="error_during_execution",
        duration_ms=5000,
        duration_api_ms=3000,
        is_error=True,
        num_turns=2,
        session_id="abcdef1234567890",
        total_cost_usd=0.15,
    )
    result = _extract_error(event, resumed=True)
    assert result is not None
    assert "error_during_execution" in result
    assert "abcdef12" in result
    assert "resumed" in result
    assert "turns: 2" in result
    assert "$0.15" in result
    assert "3000ms" in result


def test_extract_error_new_session() -> None:
    """_extract_error shows 'new' for non-resumed sessions."""
    from untether.runners.claude import _extract_error

    event = claude_schema.StreamResultMessage(
        subtype="error_during_execution",
        duration_ms=1000,
        duration_api_ms=500,
        is_error=True,
        num_turns=0,
        session_id="sess123456789012",
    )
    result = _extract_error(event, resumed=False)
    assert result is not None
    assert "new" in result
    assert "turns: 0" in result


def test_extract_error_not_error() -> None:
    """_extract_error returns None for non-error results."""
    from untether.runners.claude import _extract_error

    event = claude_schema.StreamResultMessage(
        subtype="success",
        duration_ms=1000,
        duration_api_ms=500,
        is_error=False,
        num_turns=1,
        session_id="sess123456789012",
    )
    assert _extract_error(event) is None


def test_extract_error_with_result_text() -> None:
    """_extract_error uses result text as first line when available."""
    from untether.runners.claude import _extract_error

    event = claude_schema.StreamResultMessage(
        subtype="error_during_execution",
        duration_ms=1000,
        duration_api_ms=500,
        is_error=True,
        num_turns=0,
        session_id="sess123456789012",
        result="Context window limit reached",
    )
    result = _extract_error(event, resumed=False)
    assert result is not None
    assert result.startswith("Context window limit reached")


def _live_result(
    *, cost: float, api_ms: int, is_error: bool = False, text: str = "ok"
) -> claude_schema.StreamResultMessage:
    return claude_schema.StreamResultMessage(
        subtype="success",
        duration_ms=1100,
        duration_api_ms=api_ms,
        is_error=is_error,
        num_turns=1,
        session_id="681bd6d5-aaaa-bbbb",
        result=text,
        total_cost_usd=cost,
    )


def test_889_live_turn_error_shows_this_turns_cost_not_cumulative(
    monkeypatch,
) -> None:
    """#889: a failed later turn of a live session must not print the CLI's
    session-cumulative cost / API time or the spawn-time ``new`` flag."""
    from untether.model import TurnEvent

    # The limit text arms the module-level #692 reset latch — isolate it.
    monkeypatch.setattr(claude_runner, "_RATE_LIMIT_RESET_LATCH", {})
    monkeypatch.setattr(claude_runner, "_RATE_LIMIT_ACTION_LATCH", {})
    state = ClaudeStreamState()
    state.live_mode = True
    state.factory.started(ResumeToken(engine="claude", value="681bd6d5-aaaa-bbbb"))
    # The run's own result (turn 1) — fresh session, cumulative $45.20.
    first = translate_claude_event(
        _live_result(cost=45.20, api_ms=5_000_000),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert any(isinstance(e, CompletedEvent) for e in first)
    # A wake turn hits the session limit: $0.05 more, 2 s more API time.
    limit = "You've hit your session limit · resets 5:30pm (Australia/Melbourne)"
    events = translate_claude_event(
        _live_result(cost=45.25, api_ms=5_002_000, is_error=True, text=limit),
        title="claude",
        state=state,
        factory=state.factory,
    )
    done = [e for e in events if isinstance(e, TurnEvent) and e.phase == "completed"]
    assert len(done) == 1
    error = done[0].error
    assert error is not None
    head, diag = error.split("\n", 1)
    assert head == limit
    assert "new" not in diag.split(" · ")
    assert f"live turn {state.turn}" in diag
    assert "cost: $0.05" in diag
    assert "session cost: $45.25" in diag
    assert "cost: $45.25 ·" not in diag.replace("session cost: $45.25", "")
    assert "api: 2000ms" in diag
    assert "5002000" not in diag


def test_889_live_turn_error_without_cost_delta_labels_session_cost() -> None:
    """#889: no earlier cost in this process → the only figure available is
    the session total, and it is labelled as such."""
    from untether.runners.claude import _extract_error

    event = _live_result(cost=12.38, api_ms=900, is_error=True, text="boom")
    result = _extract_error(event, resumed=False, live_turn=3)
    assert result is not None
    diag = result.split("\n", 1)[1]
    assert "live turn 3" in diag
    assert "session cost: $12.38" in diag
    assert " cost: $12.38" not in diag.replace("session cost: $12.38", "")
    # No earlier API time either: the cumulative figure is labelled too.
    assert diag.endswith("session cost: $12.38 · session api: 900ms")
    assert "new" not in diag.split(" · ")


@pytest.mark.parametrize(
    ("text", "latched"),
    [
        # A reset two hours ahead, built at run time: a fixed
        # "5:30pm" fell inside the parser's 90 s just-expired window when
        # CI ran at 17:30 Melbourne time.
        ("<reset in 2h>", True),
        (
            "You've reached your Fable 5 limit. Run /usage-credits to continue "
            "or switch models with /model.",
            True,
        ),
        # #922: the current headless wording (channelo 2026-09-07 verbatim).
        (
            "You've reached your Fable limit. Switch to another model, or manage "
            "usage credits at claude.ai/settings/usage?from=cc_cli_limit_message, "
            "to continue.",
            True,
        ),
        ("API Error: 500 internal server error", False),
    ],
)
def test_890_usage_limit_error_marks_the_turn_usage(
    monkeypatch, text: str, latched: bool
) -> None:
    """#890: a result error that (re-)arms a usage-limit latch says so on the
    turn's usage, so the bridge can coalesce repeats from later wakes."""
    from datetime import UTC, datetime, timedelta

    from untether.model import TurnEvent

    if text == "<reset in 2h>":
        text = _reset_text_at(datetime.now(UTC) + timedelta(hours=2))

    monkeypatch.setattr(claude_runner, "_RATE_LIMIT_RESET_LATCH", {})
    monkeypatch.setattr(claude_runner, "_RATE_LIMIT_ACTION_LATCH", {})
    state = ClaudeStreamState()
    state.live_mode = True
    state.factory.started(ResumeToken(engine="claude", value="681bd6d5-aaaa-bbbb"))
    translate_claude_event(
        _live_result(cost=1.0, api_ms=1000),
        title="claude",
        state=state,
        factory=state.factory,
    )
    events = translate_claude_event(
        _live_result(cost=1.0, api_ms=1000, is_error=True, text=text),
        title="claude",
        state=state,
        factory=state.factory,
    )
    (done,) = [e for e in events if isinstance(e, TurnEvent) and e.phase == "completed"]
    assert done.ok is False
    assert (done.usage or {}).get("usage_limit_latched", False) is latched


def test_889_first_turn_error_line_unchanged() -> None:
    """#889: the run's own (first) result keeps the original diagnostic line
    even in live mode."""
    state = ClaudeStreamState()
    state.live_mode = True
    state.factory.started(ResumeToken(engine="claude", value="681bd6d5-aaaa-bbbb"))
    events = translate_claude_event(
        _live_result(cost=1.5, api_ms=3000, is_error=True, text="boom"),
        title="claude",
        state=state,
        factory=state.factory,
    )
    completed = next(e for e in events if isinstance(e, CompletedEvent))
    assert completed.error == (
        "boom\nsession: 681bd6d5 · new · turns: 1 · cost: $1.50 · api: 3000ms"
    )


def _resumed_error(state: ClaudeStreamState) -> str:
    state.resumed = True
    state.factory.started(ResumeToken(engine="claude", value="681bd6d5-aaaa-bbbb"))
    events = translate_claude_event(
        _live_result(cost=1.16, api_ms=38421, is_error=True, text="boom"),
        title="claude",
        state=state,
        factory=state.factory,
    )
    completed = next(e for e in events if isinstance(e, CompletedEvent))
    assert completed.error is not None
    return completed.error.split("\n", 1)[1]


def test_889_resumed_error_shows_this_runs_cost_from_ledger() -> None:
    """#889 (resumed half): a resumed run's result carries the whole
    session's cost and API time. With the session's previous total in the
    cost ledger the line shows this run's own cost plus a labelled session
    total — not the cumulative figure as ``cost:``."""
    from untether.session_costs import get_session_cost_ledger

    # conftest's per-test in-memory ledger.
    get_session_cost_ledger().record(
        "claude", "681bd6d5-aaaa-bbbb", 1.05, resumed=False
    )
    diag = _resumed_error(ClaudeStreamState())
    assert diag == (
        "session: 681bd6d5 · resumed · turns: 1 · cost: $0.11"
        " · session cost: $1.16 · session api: 38421ms"
    )


def test_889_resumed_error_uses_absorbed_baseline() -> None:
    """#889: no ledger entry, but the resume guard absorbed the previous
    process's result — its total is the baseline."""
    state = ClaudeStreamState()
    state.absorbed_cost_baseline = 1.00
    diag = _resumed_error(state)
    assert "cost: $0.16 · session cost: $1.16" in diag


def test_889_resumed_error_without_baseline_labels_session_figures() -> None:
    """#889: no earlier total known → the figures are labelled as the
    session's, never passed off as this run's."""
    diag = _resumed_error(ClaudeStreamState())
    assert diag == (
        "session: 681bd6d5 · resumed · turns: 1"
        " · session cost: $1.16 · session api: 38421ms"
    )


# ===========================================================================
# #631 (Fix 1) — _usage_payload carries subtype
# ===========================================================================


def test_usage_payload_includes_subtype() -> None:
    """#631: the usage dict must carry the result message's ``subtype`` so
    the ``runner.empty_result`` diagnostic's ``raw_subtype`` field is
    populated from a REAL Claude Code result instead of always being
    ``None`` — previously ``_usage_payload`` never copied ``subtype`` into
    the returned dict, so the field was structurally dead."""
    from untether.runners.claude import _usage_payload

    event = claude_schema.StreamResultMessage(
        subtype="success",
        duration_ms=100,
        duration_api_ms=50,
        is_error=False,
        num_turns=0,
        session_id="sess123456789012",
    )
    usage = _usage_payload(event)
    assert usage["subtype"] == "success"


def test_usage_payload_subtype_error_during_execution() -> None:
    """A different subtype value round-trips too — not hardcoded to
    "success"."""
    from untether.runners.claude import _usage_payload

    event = claude_schema.StreamResultMessage(
        subtype="error_during_execution",
        duration_ms=100,
        duration_api_ms=50,
        is_error=True,
        num_turns=2,
        session_id="sess123456789012",
    )
    usage = _usage_payload(event)
    assert usage["subtype"] == "error_during_execution"


# ===========================================================================
# #438 — Stream idle timeout Type-A vs Type-B classification
# ===========================================================================


def test_extract_error_type_a_stream_idle_timeout() -> None:
    """Mid-generation stall: num_turns >= 1 and duration_api_ms > 0.
    Surface as Type A with hint to raise the timeout."""
    from untether.runners.claude import _extract_error

    event = claude_schema.StreamResultMessage(
        subtype="error_during_execution",
        duration_ms=635000,
        duration_api_ms=261086,
        is_error=True,
        num_turns=19,
        session_id="36693744aaaa0000",
        result="API Error: Stream idle timeout - partial response received",
    )
    result = _extract_error(event, resumed=False)
    assert result is not None
    assert "Type A" in result
    assert "Mid-generation" in result
    assert "claude_stream_idle_timeout_ms" in result
    # Type-B language must NOT appear.
    assert "Type B" not in result
    assert "no bytes" not in result.lower()


def test_extract_error_type_b_stream_idle_timeout_zero_bytes() -> None:
    """Cold-start zero-byte stall: num_turns <= 1 and duration_api_ms == 0.
    Surface as Type B and tell the user raising the timeout will NOT help."""
    from untether.runners.claude import _extract_error

    event = claude_schema.StreamResultMessage(
        subtype="error_during_execution",
        duration_ms=350000,
        duration_api_ms=0,
        is_error=True,
        num_turns=1,
        session_id="24960feabbbb0000",
        result="API Error: Stream idle timeout - partial response received",
    )
    result = _extract_error(event, resumed=True)
    assert result is not None
    assert "Type B" in result
    assert "Cold-start" in result
    assert "no bytes" in result
    assert "will NOT help" in result
    # Type-A language must NOT appear.
    assert "Type A" not in result


def test_extract_error_unrelated_failure_no_classification() -> None:
    """Non-stall errors must not gain a Type-A/B annotation."""
    from untether.runners.claude import _extract_error

    event = claude_schema.StreamResultMessage(
        subtype="error_during_execution",
        duration_ms=5000,
        duration_api_ms=3000,
        is_error=True,
        num_turns=2,
        session_id="abcdef1234567890",
        result="Tool execution failed with code 1",
    )
    result = _extract_error(event, resumed=False)
    assert result is not None
    assert "Type A" not in result
    assert "Type B" not in result
    assert "Tool execution failed" in result


# ===========================================================================
# #572 — stream_idle_class recorded on state for the bridge auto-retry gate
# ===========================================================================


def _result_event(**overrides) -> dict:
    base = {
        "type": "result",
        "subtype": "error_during_execution",
        "is_error": True,
        "num_turns": 19,
        "duration_ms": 635000,
        "duration_api_ms": 261086,
        "session_id": "36693744aaaa0000",
        "result": "API Error: Stream idle timeout - partial response received",
    }
    base.update(overrides)
    return base


def test_translate_result_records_type_a_stream_idle_class() -> None:
    """#572: a Type-A stream-idle failure stamps stream_idle_class="type_a"
    so runner_bridge can gate the bounded auto-retry via engine_state."""
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(_result_event()),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.stream_idle_class == "type_a"


def test_translate_result_records_type_b_stream_idle_class() -> None:
    """#572: a cold-start zero-byte stall stamps "type_b" — never retried."""
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(_result_event(num_turns=1, duration_api_ms=0)),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.stream_idle_class == "type_b"


def test_translate_result_non_stall_error_no_stream_idle_class() -> None:
    """#572: unrelated failures leave stream_idle_class None."""
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(_result_event(result="Tool execution failed with code 1")),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.stream_idle_class is None


def test_translate_result_ok_clears_stream_idle_class() -> None:
    """#572: a successful result resets any stale classification."""
    state = ClaudeStreamState()
    state.stream_idle_class = "type_a"
    translate_claude_event(
        _decode_event(_result_event(is_error=False, subtype="success", result="done")),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.stream_idle_class is None


# ===========================================================================
# #438 — claude_stream_idle_timeout_ms config knob
# ===========================================================================


def test_env_stream_idle_timeout_configured_value(monkeypatch, tmp_path) -> None:
    """[watchdog] claude_stream_idle_timeout_ms in untether.toml is honoured."""
    monkeypatch.delenv("CLAUDE_STREAM_IDLE_TIMEOUT_MS", raising=False)

    from untether import runners as untether_runners
    from untether.settings import (
        TelegramTransportSettings,
        UntetherSettings,
        WatchdogSettings,
    )

    settings = UntetherSettings(
        transport="telegram",
        transports={
            "telegram": TelegramTransportSettings(
                bot_token="test:token",
                chat_id=12345,
                allow_any_user=True,
            )
        },
        watchdog=WatchdogSettings(claude_stream_idle_timeout_ms=600_000),
    )

    monkeypatch.setattr(
        untether_runners.claude,
        "load_settings_if_exists",
        lambda: (settings, tmp_path / "untether.toml"),
    )

    runner = ClaudeRunner(claude_cmd="claude")
    env = runner.env(state=None)
    assert env is not None
    assert env["CLAUDE_STREAM_IDLE_TIMEOUT_MS"] == "600000"


def test_env_stream_idle_timeout_settings_load_failure_falls_back(
    monkeypatch,
) -> None:
    """If settings can't load, the hardcoded 300000 default still applies."""
    monkeypatch.delenv("CLAUDE_STREAM_IDLE_TIMEOUT_MS", raising=False)

    from untether import runners as untether_runners

    def _boom():
        raise RuntimeError("settings load failed")

    monkeypatch.setattr(
        untether_runners.claude,
        "load_settings_if_exists",
        _boom,
    )

    runner = ClaudeRunner(claude_cmd="claude")
    env = runner.env(state=None)
    assert env is not None
    assert env["CLAUDE_STREAM_IDLE_TIMEOUT_MS"] == "300000"


# ===========================================================================
# #361 — runtime env audit hook on system.init
# ===========================================================================


def test_env_audit_emits_warning_on_leaked_var(monkeypatch) -> None:
    """`_maybe_audit_env` warns once per leaked name when /proc shows it."""
    from structlog.testing import capture_logs

    from untether.runners.claude import _maybe_audit_env

    monkeypatch.setattr(
        claude_runner, "audit_proc_env", lambda pid, **kw: ["BWS_ACCESS_TOKEN"]
    )
    monkeypatch.setattr(claude_runner, "load_settings_if_exists", lambda: None)

    state = ClaudeStreamState()
    state.pid = 4242
    with capture_logs() as logs:
        _maybe_audit_env(state, "session-abc")

    leaked = [
        record
        for record in logs
        if record.get("event") == "claude.env_audit.leaked_var"
    ]
    assert len(leaked) == 1
    assert leaked[0]["name"] == "BWS_ACCESS_TOKEN"
    assert leaked[0]["pid"] == 4242
    assert leaked[0]["session_id"] == "session-abc"
    assert state.audited is True
    assert "BWS_ACCESS_TOKEN" in state.audited_leaks


def test_env_audit_dedups_per_session(monkeypatch) -> None:
    """Repeat calls don't re-warn for the same (session, name) pair."""
    from structlog.testing import capture_logs

    from untether.runners.claude import _maybe_audit_env

    monkeypatch.setattr(
        claude_runner, "audit_proc_env", lambda pid, **kw: ["BWS_ACCESS_TOKEN"]
    )
    monkeypatch.setattr(claude_runner, "load_settings_if_exists", lambda: None)

    state = ClaudeStreamState()
    state.pid = 4242
    with capture_logs() as logs:
        _maybe_audit_env(state, "session-abc")
        # Second call is a no-op because state.audited is True.
        _maybe_audit_env(state, "session-abc")

    leaked = [
        record
        for record in logs
        if record.get("event") == "claude.env_audit.leaked_var"
    ]
    assert len(leaked) == 1


def test_env_audit_skipped_when_pid_missing(monkeypatch) -> None:
    """No PID → silent no-op (audit_proc_env never called)."""
    from untether.runners.claude import _maybe_audit_env

    called = {"n": 0}

    def fake_audit(pid, **kw):
        called["n"] += 1
        return []

    monkeypatch.setattr(claude_runner, "audit_proc_env", fake_audit)
    monkeypatch.setattr(claude_runner, "load_settings_if_exists", lambda: None)

    state = ClaudeStreamState()  # pid=None by default
    _maybe_audit_env(state, "session-abc")
    assert called["n"] == 0


def test_env_audit_disabled_via_settings(monkeypatch) -> None:
    """`security.env_audit = False` skips the audit even when PID is set."""
    from untether.runners.claude import _maybe_audit_env

    called = {"n": 0}

    def fake_audit(pid, **kw):
        called["n"] += 1
        return ["BWS_ACCESS_TOKEN"]

    class _Sec:
        env_audit = False

    class _Settings:
        security = _Sec()

    monkeypatch.setattr(claude_runner, "audit_proc_env", fake_audit)
    monkeypatch.setattr(
        claude_runner,
        "load_settings_if_exists",
        lambda: (_Settings(), Path("/tmp/none")),
    )

    state = ClaudeStreamState()
    state.pid = 4242
    _maybe_audit_env(state, "session-abc")
    assert called["n"] == 0
    # state.audited still flips to True so we don't keep retrying.
    assert state.audited is True


# ===========================================================================
# #361 — env -i wrap helper
# ===========================================================================


def test_wrap_with_env_i_prefixes_cmd_with_env_i_kvs() -> None:
    from untether.utils.subprocess import wrap_with_env_i

    cmd = ["claude", "-p", "hello"]
    env = {"PATH": "/usr/bin", "HOME": "/home/u"}
    wrapped = wrap_with_env_i(cmd, env)

    # First arg is path to env, second is "-i", then KEY=VAL pairs, then cmd.
    assert wrapped[0].endswith("env")
    assert wrapped[1] == "-i"
    assert "PATH=/usr/bin" in wrapped[2:4]
    assert "HOME=/home/u" in wrapped[2:4]
    assert wrapped[-3:] == ["claude", "-p", "hello"]


def test_wrap_with_env_i_passes_only_provided_env() -> None:
    """The env wrap only forwards keys present in the env dict — host vars
    stripped at the boundary even if upstream tries to read /etc/environment.
    """
    from untether.utils.subprocess import wrap_with_env_i

    env = {"PATH": "/usr/bin"}
    wrapped = wrap_with_env_i(["claude"], env)

    # Only one KEY=VAL between "-i" and "claude".
    kv_pairs = [a for a in wrapped[2:-1] if "=" in a]
    assert kv_pairs == ["PATH=/usr/bin"]


def test_redact_env_i_args_masks_values_between_i_and_program() -> None:
    """Spawn-log redaction hides KEY=VALUE secrets after env -i but keeps
    the actual program args visible (#361 follow-up — without this,
    `subprocess.spawn` would leak OPENAI_API_KEY etc. into journald).
    """
    from untether.utils.subprocess import redact_env_i_args

    cmd = [
        "/usr/bin/env",
        "-i",
        "PATH=/usr/bin",
        "OPENAI_API_KEY=sk-secret",
        "/home/nathan/.local/bin/claude",
        "--output-format",
        "stream-json",
        "--effort",
        "xhigh",
    ]
    redacted = redact_env_i_args(cmd)
    assert redacted[0] == "/usr/bin/env"
    assert redacted[1] == "-i"
    assert "PATH=***" in redacted
    assert "OPENAI_API_KEY=***" in redacted
    # Program path + args are preserved verbatim
    assert "/home/nathan/.local/bin/claude" in redacted
    assert "--effort" in redacted
    assert "xhigh" in redacted
    # No raw secret value made it through
    assert all("sk-secret" not in arg for arg in redacted)


def test_redact_env_i_args_passthrough_when_not_env_wrapped() -> None:
    """When cmd doesn't start with `env -i`, no redaction happens."""
    from untether.utils.subprocess import redact_env_i_args

    cmd = ["claude", "--output-format", "stream-json", "--effort", "xhigh"]
    assert redact_env_i_args(cmd) == cmd


# ── #333 — post-result idle timeout & turn-complete UX signal ─────────────


def test_translate_result_arms_post_result_idle_timer() -> None:
    """A `result` event sets `state.result_received_at` for the watchdog."""
    state = ClaudeStreamState()
    assert state.result_received_at is None

    event = claude_schema.StreamResultMessage(
        subtype="success",
        duration_ms=100,
        duration_api_ms=50,
        is_error=False,
        num_turns=1,
        session_id="post-result-timer-session",
        result="done",
    )
    translate_claude_event(
        event,
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.result_received_at is not None
    assert state.result_received_at > 0


def test_translate_result_emits_turn_complete_meta() -> None:
    """Successful result emits supplementary StartedEvent with complete hint."""
    state = ClaudeStreamState()
    event = claude_schema.StreamResultMessage(
        subtype="success",
        duration_ms=100,
        duration_api_ms=50,
        is_error=False,
        num_turns=1,
        session_id="turn-complete-session",
        result="done",
    )
    events = translate_claude_event(
        event,
        title="claude",
        state=state,
        factory=state.factory,
    )
    started = [evt for evt in events if isinstance(evt, StartedEvent)]
    completed = [evt for evt in events if isinstance(evt, CompletedEvent)]
    assert len(started) == 1
    assert len(completed) == 1
    assert started[0].meta == {"complete": "✓ turn complete"}
    # CompletedEvent must remain the LAST event for the 3-event contract.
    assert events[-1] is completed[0]


def test_translate_result_skips_complete_meta_on_error() -> None:
    """Errored result does NOT add the turn-complete meta hint."""
    state = ClaudeStreamState()
    event = claude_schema.StreamResultMessage(
        subtype="error_during_execution",
        duration_ms=100,
        duration_api_ms=50,
        is_error=True,
        num_turns=1,
        session_id="errored-session",
    )
    events = translate_claude_event(
        event,
        title="claude",
        state=state,
        factory=state.factory,
    )
    started = [evt for evt in events if isinstance(evt, StartedEvent)]
    completed = [evt for evt in events if isinstance(evt, CompletedEvent)]
    assert len(started) == 0  # no supplementary started for failures
    assert len(completed) == 1
    assert completed[0].ok is False


@pytest.mark.anyio
async def test_post_result_idle_watchdog_fires_when_clean(monkeypatch) -> None:
    """Past the timeout with no pending approvals → stdin is closed."""
    import anyio

    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )

    # Ensure registries are clean.
    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = ClaudeRunner(claude_cmd="claude")
    state = ClaudeStreamState()
    # Seed the factory with a resume token so the watchdog can find the sid.
    state.factory.started(
        ResumeToken(engine="claude", value="watchdog-clean-session"),
    )
    # Arm the timer: pretend the result event landed 1000s ago.
    state.result_received_at = time.monotonic() - 1000.0

    closed = anyio.Event()

    class FakeStdin:
        async def aclose(self) -> None:
            closed.set()

    fake_stdin = FakeStdin()
    reader_done = anyio.Event()

    # Patch sleep so the watchdog ticks immediately.
    real_sleep = anyio.sleep

    async def fast_sleep(s: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr("untether.runners.claude.anyio.sleep", fast_sleep)

    class _StubLogger:
        def info(self, *a, **k) -> None:
            pass

        def warning(self, *a, **k) -> None:
            pass

        def debug(self, *a, **k) -> None:
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            runner._post_result_idle_watchdog,
            state,
            fake_stdin,
            reader_done,
            _StubLogger(),
            60.0,
        )
        # Give the task one tick to detect the expired timer + close.
        with anyio.move_on_after(2.0):
            await closed.wait()
        tg.cancel_scope.cancel()

    assert closed.is_set(), "watchdog should have closed stdin"


@pytest.mark.anyio
async def test_post_result_idle_watchdog_defers_when_pending_approval(
    monkeypatch,
) -> None:
    """An in-flight approval suppresses the close, re-arming the timer."""
    import anyio

    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )

    sid = "watchdog-deferred-session"
    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()
    _REQUEST_TO_SESSION["req_pending"] = sid
    try:
        runner = ClaudeRunner(claude_cmd="claude")
        state = ClaudeStreamState()
        state.factory.started(ResumeToken(engine="claude", value=sid))
        original_armed = time.monotonic() - 1000.0
        state.result_received_at = original_armed

        closed = anyio.Event()

        class FakeStdin:
            async def aclose(self) -> None:
                closed.set()

        real_sleep = anyio.sleep

        async def fast_sleep(s: float) -> None:
            await real_sleep(0)

        monkeypatch.setattr("untether.runners.claude.anyio.sleep", fast_sleep)

        class _StubLogger:
            def info(self, *a, **k) -> None:
                pass

            def warning(self, *a, **k) -> None:
                pass

            def debug(self, *a, **k) -> None:
                pass

        reader_done = anyio.Event()
        async with anyio.create_task_group() as tg:
            tg.start_soon(
                runner._post_result_idle_watchdog,
                state,
                FakeStdin(),
                reader_done,
                _StubLogger(),
                60.0,
            )
            # Let the watchdog tick a few times, then signal reader_done so
            # the loop exits without our needing to wait.
            for _ in range(5):
                await real_sleep(0)
            reader_done.set()
            tg.cancel_scope.cancel()

        assert not closed.is_set(), (
            "watchdog must not close stdin while approval pending"
        )
        # The timer was re-armed (pushed forward), so result_received_at
        # should now be more recent than the original arming.
        assert state.result_received_at is not None
        assert state.result_received_at > original_armed
    finally:
        _REQUEST_TO_SESSION.pop("req_pending", None)


# ───── #507 — dead ScheduleWakeup outside /loop shortcut ───────────────


@pytest.mark.anyio
async def test_dead_schedule_wakeup_shortens_post_result_timeout(
    monkeypatch,
) -> None:
    """When ScheduleWakeup armed during the run AND /loop is OFF for the
    chat, ``_post_result_idle_watchdog`` cuts its effective timeout to
    ``max_armed_delay + 60s`` so the session closes within delay+grace
    instead of waiting the default 600s. Validates the fix for #507.
    """
    import anyio

    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )
    from untether.runners.run_options import EngineRunOptions, apply_run_options
    from untether.utils.paths import set_run_channel_id

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = ClaudeRunner(claude_cmd="claude")
    state = ClaudeStreamState()
    state.factory.started(
        ResumeToken(engine="claude", value="watchdog-dead-wakeup-session"),
    )
    # ScheduleWakeup armed with delaySeconds=75 → scalar high-water-mark
    # tracks 75.0. #544: the scalar replaced the per-tool_id
    # ``live_wakeups_arm_delay`` dict so the value survives
    # ``_clear_background_handle`` for the rest of the turn.
    state.live_wakeups["toolu_W"] = time.monotonic() + 75.0
    state.last_schedule_wakeup_arm_delay = 75.0
    # Pretend the result event landed 200s ago — past the dead-wakeup
    # effective_timeout (75 + 60 = 135s) but still well below the default
    # 600s timeout.
    state.result_received_at = time.monotonic() - 200.0

    closed = anyio.Event()

    class FakeStdin:
        async def aclose(self) -> None:
            closed.set()

    fake_stdin = FakeStdin()
    reader_done = anyio.Event()

    real_sleep = anyio.sleep

    async def fast_sleep(s: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr("untether.runners.claude.anyio.sleep", fast_sleep)

    captured_logs: list[dict] = []

    class _StubLogger:
        def info(self, event: str = "", **kwargs) -> None:
            captured_logs.append({"event": event, **kwargs})

        def warning(self, *a, **k) -> None:
            pass

        def debug(self, *a, **k) -> None:
            pass

    # /loop OFF for the chat (default). Set a chat_id so the shortcut
    # finds it.
    token = set_run_channel_id(12345)
    try:
        with apply_run_options(EngineRunOptions(loop_enabled=False)):
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    runner._post_result_idle_watchdog,
                    state,
                    fake_stdin,
                    reader_done,
                    _StubLogger(),
                    600.0,  # default timeout — shortcut should cut to 135s
                )
                with anyio.move_on_after(2.0):
                    await closed.wait()
                tg.cancel_scope.cancel()
    finally:
        from untether.utils.paths import reset_run_channel_id

        reset_run_channel_id(token)

    assert closed.is_set(), "watchdog should have closed stdin"
    # Verify the closing log marked dead_wakeup=True with the shortened
    # effective_timeout.
    closing = next(
        (
            lg
            for lg in captured_logs
            if lg["event"] == "claude.post_result_idle.closing_stdin"
        ),
        None,
    )
    assert closing is not None
    assert closing["dead_wakeup"] is True
    assert closing["effective_timeout_s"] == 135.0


@pytest.mark.anyio
async def test_active_loop_preserves_default_post_result_timeout(
    monkeypatch,
) -> None:
    """When /loop is ON for the chat, the dead-wakeup shortcut must NOT
    apply — the wakeup is legitimate background work. The watchdog should
    use the full default timeout.
    """
    import anyio

    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )
    from untether.runners.run_options import EngineRunOptions, apply_run_options
    from untether.utils.paths import set_run_channel_id

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = ClaudeRunner(claude_cmd="claude")
    state = ClaudeStreamState()
    state.factory.started(
        ResumeToken(engine="claude", value="watchdog-loop-on-session"),
    )
    state.live_wakeups["toolu_W"] = time.monotonic() + 75.0
    state.last_schedule_wakeup_arm_delay = 75.0
    # Pretend result landed 200s ago — past the dead-wakeup shortcut
    # threshold (135s), but well below the 600s default timeout. With
    # /loop ON the watchdog should NOT close stdin yet.
    state.result_received_at = time.monotonic() - 200.0

    closed = anyio.Event()

    class FakeStdin:
        async def aclose(self) -> None:
            closed.set()

    fake_stdin = FakeStdin()
    reader_done = anyio.Event()

    real_sleep = anyio.sleep

    async def fast_sleep(s: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr("untether.runners.claude.anyio.sleep", fast_sleep)

    class _StubLogger:
        def info(self, *a, **k) -> None:
            pass

        def warning(self, *a, **k) -> None:
            pass

        def debug(self, *a, **k) -> None:
            pass

    token = set_run_channel_id(12345)
    try:
        with apply_run_options(EngineRunOptions(loop_enabled=True)):
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    runner._post_result_idle_watchdog,
                    state,
                    fake_stdin,
                    reader_done,
                    _StubLogger(),
                    600.0,
                )
                # Tick a few times, then signal reader_done.
                for _ in range(10):
                    await real_sleep(0)
                reader_done.set()
                tg.cancel_scope.cancel()
    finally:
        from untether.utils.paths import reset_run_channel_id

        reset_run_channel_id(token)

    assert not closed.is_set(), "with /loop ON, dead-wakeup shortcut must not fire"


@pytest.mark.anyio
async def test_dead_schedule_wakeup_shortens_post_result_after_tool_result_cleared(
    monkeypatch,
) -> None:
    """#544: full lifecycle test for the #507 redux fix.

    The original #507 unit tests directly seeded ``state.live_wakeups_arm_delay``
    and bypassed ``_clear_background_handle``, which is why the rc11 fix
    appeared green in CI but failed on channelo rc15 in production. This
    test exercises the real translate path — tool_use → tool_result → result
    — so the scalar high-water-mark MUST survive ``_clear_background_handle``
    for the dead-wakeup shortcut to engage.
    """
    import anyio

    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )
    from untether.runners.run_options import EngineRunOptions, apply_run_options
    from untether.utils.paths import set_run_channel_id

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="redux-session"))

    # 1. tool_use ScheduleWakeup(delaySeconds=120) → register arm-delay
    translate_claude_event(
        _decode_event(
            _make_tool_use_event("ScheduleWakeup", "toolu_W", {"delaySeconds": 120})
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert "toolu_W" in state.live_wakeups
    assert state.last_schedule_wakeup_arm_delay == 120.0

    # 2. tool_result → _clear_background_handle pops live_wakeups but the
    # scalar high-water-mark MUST survive.
    translate_claude_event(
        _decode_event(_make_tool_result_event("toolu_W")),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert "toolu_W" not in state.live_wakeups, "tool_result must clear dict"
    assert state.last_schedule_wakeup_arm_delay == 120.0, (
        "scalar must survive _clear_background_handle (#544 regression check)"
    )

    # 3. Pretend the result event landed 200s ago — past the dead-wakeup
    # effective_timeout (120 + 60 = 180s).
    state.result_received_at = time.monotonic() - 200.0

    # 4. Run the watchdog. With /loop OFF and scalar populated, it should
    # close stdin and stamp ``dead_wakeup=True effective_timeout_s=180.0``.
    closed = anyio.Event()

    class FakeStdin:
        async def aclose(self) -> None:
            closed.set()

    fake_stdin = FakeStdin()
    reader_done = anyio.Event()

    real_sleep = anyio.sleep

    async def fast_sleep(s: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr("untether.runners.claude.anyio.sleep", fast_sleep)

    captured_logs: list[dict] = []

    class _StubLogger:
        def info(self, event: str = "", **kwargs) -> None:
            captured_logs.append({"event": event, **kwargs})

        def warning(self, *a, **k) -> None:
            pass

        def debug(self, *a, **k) -> None:
            pass

    runner = ClaudeRunner(claude_cmd="claude")
    token = set_run_channel_id(54321)
    try:
        with apply_run_options(EngineRunOptions(loop_enabled=False)):
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    runner._post_result_idle_watchdog,
                    state,
                    fake_stdin,
                    reader_done,
                    _StubLogger(),
                    600.0,
                )
                with anyio.move_on_after(2.0):
                    await closed.wait()
                tg.cancel_scope.cancel()
    finally:
        from untether.utils.paths import reset_run_channel_id

        reset_run_channel_id(token)

    assert closed.is_set(), "watchdog should have closed stdin"
    closing = next(
        (
            lg
            for lg in captured_logs
            if lg["event"] == "claude.post_result_idle.closing_stdin"
        ),
        None,
    )
    assert closing is not None
    assert closing["dead_wakeup"] is True
    assert closing["effective_timeout_s"] == 180.0


def test_multiple_schedule_wakeups_in_one_turn_use_max_delay() -> None:
    """Two ScheduleWakeup calls in a single turn — the scalar must hold the
    longest arm-delay so a 60s wakeup followed by a 240s wakeup still cuts
    the watchdog timeout to 240 + 60 = 300s, not 60 + 60 = 120s.
    """
    state = ClaudeStreamState()

    translate_claude_event(
        _decode_event(
            _make_tool_use_event("ScheduleWakeup", "toolu_W1", {"delaySeconds": 60})
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.last_schedule_wakeup_arm_delay == 60.0

    translate_claude_event(
        _decode_event(
            _make_tool_use_event("ScheduleWakeup", "toolu_W2", {"delaySeconds": 240})
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.last_schedule_wakeup_arm_delay == 240.0, "max wins"

    # A SHORTER arm after a longer one must NOT replace the high-water-mark.
    translate_claude_event(
        _decode_event(
            _make_tool_use_event("ScheduleWakeup", "toolu_W3", {"delaySeconds": 120})
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.last_schedule_wakeup_arm_delay == 240.0, (
        "shorter delays must not shrink the high-water-mark"
    )


def test_new_user_turn_resets_schedule_wakeup_arm_delay() -> None:
    """A fresh user prompt (StreamUserMessage with non-tool_result content)
    must reset the per-turn scalar so the next turn — if it does NOT call
    ScheduleWakeup — falls back to the default 600s post-result timeout.
    """
    state = ClaudeStreamState()

    # Turn 1: ScheduleWakeup armed
    translate_claude_event(
        _decode_event(
            _make_tool_use_event("ScheduleWakeup", "toolu_W", {"delaySeconds": 90})
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    translate_claude_event(
        _decode_event(_make_tool_result_event("toolu_W")),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.last_schedule_wakeup_arm_delay == 90.0

    # Turn 2: a real user prompt arrives as a StreamUserMessage with a text
    # block (NOT a tool_result block). The reset path must fire.
    user_text_event = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {"type": "text", "text": "Please continue with the next step."}
            ],
        },
    }
    translate_claude_event(
        _decode_event(user_text_event),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.last_schedule_wakeup_arm_delay is None, (
        "new user prompt must clear the per-turn arm-delay (#544)"
    )


def test_mixed_user_message_does_not_reset_arm_delay() -> None:
    """A user message that contains BOTH tool_results AND non-tool_result
    blocks (rare in practice but allowed by the protocol) must preserve
    the scalar — the tool turn is still in flight at that point, so the
    new-turn reset path is suppressed when any tool_result is present.
    """
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(
            _make_tool_use_event("ScheduleWakeup", "toolu_W", {"delaySeconds": 90})
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )

    mixed_event = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_W",
                    "content": "ok",
                    "is_error": False,
                },
                {"type": "text", "text": "noise"},
            ],
        },
    }
    translate_claude_event(
        _decode_event(mixed_event),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.last_schedule_wakeup_arm_delay == 90.0, (
        "mixed user message must NOT clear the scalar (#544 edge case)"
    )


def test_bg_bash_register_sets_launched_at() -> None:
    """#333: ``Bash(run_in_background=True)`` tool_use sets the
    ``last_bg_bash_launched_at`` scalar (monotonic timestamp) in
    addition to populating the ``live_bg_bashes`` set.
    """
    state = ClaudeStreamState()
    assert state.last_bg_bash_launched_at is None

    before = time.monotonic()
    translate_claude_event(
        _decode_event(
            _make_tool_use_event(
                "Bash", "toolu_B1", {"command": "sleep 30 &", "run_in_background": True}
            )
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    after = time.monotonic()
    assert "toolu_B1" in state.live_bg_bashes
    assert state.last_bg_bash_launched_at is not None
    assert before <= state.last_bg_bash_launched_at <= after


def test_bg_bash_tool_result_preserves_launched_at() -> None:
    """#333 regression check (mirrors #544): the scalar high-water-mark
    must survive ``_clear_background_handle`` so the post-result idle
    watchdog tick log can see that a bg-bash was launched even after
    the tool_result pops the entry from ``live_bg_bashes``.
    """
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(
            _make_tool_use_event(
                "Bash",
                "toolu_B1",
                {"command": "tail -f log &", "run_in_background": True},
            )
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    launched_at = state.last_bg_bash_launched_at
    assert launched_at is not None

    translate_claude_event(
        _decode_event(_make_tool_result_event("toolu_B1")),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert "toolu_B1" not in state.live_bg_bashes, "tool_result must clear set"
    assert state.last_bg_bash_launched_at == launched_at, (
        "scalar must survive _clear_background_handle (#333 regression check)"
    )


def test_multiple_bg_bashes_use_most_recent_launched_at() -> None:
    """Two bg-bash launches in one turn — the scalar holds the MOST RECENT
    launch timestamp. Unlike ScheduleWakeup arm-delay (where max-of-delays
    wins), bg-bashes use last-write because the timestamp itself is
    monotonically increasing.
    """
    state = ClaudeStreamState()

    translate_claude_event(
        _decode_event(
            _make_tool_use_event(
                "Bash", "toolu_B1", {"command": "x &", "run_in_background": True}
            )
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    first = state.last_bg_bash_launched_at
    assert first is not None

    # Small artificial gap so monotonic ticks forward.
    time.sleep(0.001)

    translate_claude_event(
        _decode_event(
            _make_tool_use_event(
                "Bash", "toolu_B2", {"command": "y &", "run_in_background": True}
            )
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    second = state.last_bg_bash_launched_at
    assert second is not None
    assert second > first, "most-recent launch wins (monotonic last-write)"


def test_new_user_turn_resets_bg_bash_launched_at() -> None:
    """#333: a fresh user prompt (StreamUserMessage with non-tool_result
    content) must reset the per-turn scalar. Mirrors the #544 reset
    semantics for ``last_schedule_wakeup_arm_delay``.
    """
    state = ClaudeStreamState()

    # Turn 1: bg-bash launched + tool_result confirmed
    translate_claude_event(
        _decode_event(
            _make_tool_use_event(
                "Bash", "toolu_B1", {"command": "z &", "run_in_background": True}
            )
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    translate_claude_event(
        _decode_event(_make_tool_result_event("toolu_B1")),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.last_bg_bash_launched_at is not None

    # Turn 2: fresh user prompt (text-only StreamUserMessage)
    user_text_event = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [{"type": "text", "text": "next step please"}],
        },
    }
    translate_claude_event(
        _decode_event(user_text_event),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.last_bg_bash_launched_at is None, (
        "new user prompt must clear the per-turn launch tracker (#333)"
    )


def test_mixed_user_message_does_not_reset_bg_bash_launched_at() -> None:
    """A user message that contains BOTH tool_results AND non-tool_result
    blocks must preserve the scalar — the tool turn is still in flight
    so the new-turn reset path is suppressed when any tool_result is
    present. Mirrors the #544 mixed-batch edge case.
    """
    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(
            _make_tool_use_event(
                "Bash", "toolu_B1", {"command": "z &", "run_in_background": True}
            )
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    launched_at = state.last_bg_bash_launched_at
    assert launched_at is not None

    mixed_event = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_B1",
                    "content": "ok",
                    "is_error": False,
                },
                {"type": "text", "text": "noise"},
            ],
        },
    }
    translate_claude_event(
        _decode_event(mixed_event),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert state.last_bg_bash_launched_at == launched_at, (
        "mixed user message must NOT clear the scalar (#333 edge case)"
    )


@pytest.mark.anyio
async def test_post_result_idle_watchdog_emits_lifecycle_logs(monkeypatch) -> None:
    """#333: the watchdog MUST emit ``task_started`` at startup,
    ``tick`` every iteration, and ``task_exited`` on every exit path.

    This is the load-bearing diagnostic for the channelo silent-failure
    scenario. The four candidate causes (result_received_at never set /
    post_result_idle_enabled False / reader_done set early / task
    crashed) cannot be discriminated without entry/exit/tick logs.
    """
    import anyio

    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )
    from untether.runners.run_options import EngineRunOptions, apply_run_options
    from untether.utils.paths import set_run_channel_id

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="instrumentation-session"))
    # Arm the watchdog by pretending result landed 700s ago (past the
    # 600s default timeout so a tick should observe ``would_close=True``
    # and the loop should close stdin).
    state.result_received_at = time.monotonic() - 700.0

    closed = anyio.Event()

    class FakeStdin:
        async def aclose(self) -> None:
            closed.set()

    fake_stdin = FakeStdin()
    reader_done = anyio.Event()

    real_sleep = anyio.sleep

    async def fast_sleep(s: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr("untether.runners.claude.anyio.sleep", fast_sleep)

    captured_logs: list[dict] = []

    class _StubLogger:
        def info(self, event: str = "", **kwargs) -> None:
            captured_logs.append({"event": event, "level": "info", **kwargs})

        def warning(self, event: str = "", **kwargs) -> None:
            captured_logs.append({"event": event, "level": "warning", **kwargs})

        def debug(self, *a, **k) -> None:
            pass

        def error(self, *a, **k) -> None:
            pass

    runner = ClaudeRunner(claude_cmd="claude")
    token = set_run_channel_id(54321)
    try:
        with apply_run_options(EngineRunOptions(loop_enabled=False)):
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    runner._post_result_idle_watchdog,
                    state,
                    fake_stdin,
                    reader_done,
                    _StubLogger(),
                    600.0,
                )
                with anyio.move_on_after(2.0):
                    await closed.wait()
                tg.cancel_scope.cancel()
    finally:
        from untether.utils.paths import reset_run_channel_id

        reset_run_channel_id(token)

    events = [lg["event"] for lg in captured_logs]
    assert "claude.post_result_idle.task_started" in events, (
        "task_started must fire at entry (#333)"
    )
    assert any(e == "claude.post_result_idle.tick" for e in events), (
        "tick must fire at least once (#333)"
    )
    assert "claude.post_result_idle.closing_stdin" in events
    assert "claude.post_result_idle.task_exited" in events, (
        "task_exited must fire on every exit path (#333)"
    )

    # Verify ordering: task_started before any tick, task_exited last.
    assert events.index("claude.post_result_idle.task_started") < events.index(
        "claude.post_result_idle.tick"
    )
    assert events[-1] == "claude.post_result_idle.task_exited"

    # The closing exit path tags reason="stdin_closed".
    exit_log = next(
        lg
        for lg in captured_logs
        if lg["event"] == "claude.post_result_idle.task_exited"
    )
    assert exit_log["reason"] == "stdin_closed"

    # The first armed tick should show ``would_close=True`` since elapsed
    # (700s) > effective_timeout (600s) and no pending requests.
    armed_ticks = [
        lg
        for lg in captured_logs
        if lg["event"] == "claude.post_result_idle.tick" and lg["armed"] is True
    ]
    assert armed_ticks, "at least one armed tick expected"
    assert armed_ticks[0]["would_close"] is True


@pytest.mark.anyio
async def test_post_result_idle_watchdog_exits_reader_done_on_reader_done(
    monkeypatch,
) -> None:
    """#333: when ``reader_done`` is set before the timeout expires, the
    watchdog must exit with ``reason=reader_done`` — not ``stdin_closed``
    or ``cancelled``. This is the normal-flow exit path (subprocess
    finished naturally, no need for the safety-net to close stdin).
    """
    import anyio

    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="reader-done-session"))
    # Don't set result_received_at — keeps the watchdog in the
    # ``armed=False`` continue path, so it can't possibly close stdin
    # on its own and any exit MUST be reader_done.

    class FakeStdin:
        async def aclose(self) -> None:
            pass

    reader_done = anyio.Event()

    real_sleep = anyio.sleep

    async def fast_sleep(s: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr("untether.runners.claude.anyio.sleep", fast_sleep)

    captured_logs: list[dict] = []

    class _StubLogger:
        def info(self, event: str = "", **kwargs) -> None:
            captured_logs.append({"event": event, **kwargs})

        def warning(self, *a, **k) -> None:
            pass

        def debug(self, *a, **k) -> None:
            pass

    runner = ClaudeRunner(claude_cmd="claude")
    async with anyio.create_task_group() as tg:
        tg.start_soon(
            runner._post_result_idle_watchdog,
            state,
            FakeStdin(),
            reader_done,
            _StubLogger(),
            600.0,
        )
        # Let the watchdog tick at least once in the unarmed branch.
        await real_sleep(0.05)
        reader_done.set()

    exit_log = next(
        (
            lg
            for lg in captured_logs
            if lg["event"] == "claude.post_result_idle.task_exited"
        ),
        None,
    )
    assert exit_log is not None
    assert exit_log["reason"] == "reader_done"


# ── #799: unarmed post_result_idle ticks are DEBUG, not INFO ────────────────


async def _run_idle_watchdog_ticks(
    monkeypatch, state: ClaudeStreamState, *, timeout_s: float = 600.0
) -> list[dict]:
    """Drive ``_post_result_idle_watchdog`` for many fast ticks through a
    real structlog logger and return the captured log entries."""
    from untether.runners.claude import ClaudeRunner

    real_sleep = anyio.sleep

    async def fast_sleep(s: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr("untether.runners.claude.anyio.sleep", fast_sleep)

    class FakeStdin:
        async def aclose(self) -> None:
            pass

    reader_done = anyio.Event()
    runner = ClaudeRunner(claude_cmd="claude")
    with structlog.testing.capture_logs() as logs:
        async with anyio.create_task_group() as tg:
            tg.start_soon(
                runner._post_result_idle_watchdog,
                state,
                FakeStdin(),
                reader_done,
                structlog.get_logger("untether.test"),
                timeout_s,
            )
            await real_sleep(0.05)
            reader_done.set()
    return logs


def _ticks(logs: list[dict]) -> list[dict]:
    return [lg for lg in logs if lg["event"] == "claude.post_result_idle.tick"]


@pytest.mark.anyio
async def test_post_result_idle_unarmed_tick_logs_at_debug(monkeypatch) -> None:
    claude_runner._REQUEST_TO_SESSION.clear()
    claude_runner._PENDING_ASK_REQUESTS.clear()
    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="unarmed-799"))

    logs = await _run_idle_watchdog_ticks(monkeypatch, state)

    ticks = _ticks(logs)
    assert len(ticks) >= 2, "watchdog should have ticked several times"
    assert all(t["armed"] is False for t in ticks)
    assert all(t["log_level"] == "debug" for t in ticks), [
        t["log_level"] for t in ticks
    ]
    assert not any(lg["event"] == "claude.post_result_idle.armed" for lg in logs)
    # Lifecycle bookends stay INFO.
    levels = {lg["event"]: lg["log_level"] for lg in logs}
    assert levels["claude.post_result_idle.task_started"] == "info"
    assert levels["claude.post_result_idle.task_exited"] == "info"


@pytest.mark.anyio
async def test_post_result_idle_unarmed_tick_waiting_on_user_stays_info(
    monkeypatch,
) -> None:
    # #696's greppable "this run is waiting on the user" marker survives.
    claude_runner._REQUEST_TO_SESSION.clear()
    claude_runner._PENDING_ASK_REQUESTS.clear()
    claude_runner._REQUEST_TO_SESSION["req_799"] = "waiting-799"
    claude_runner._PENDING_ASK_REQUESTS["req_799"] = (123, "Which one?")
    try:
        state = ClaudeStreamState()
        state.factory.started(ResumeToken(engine="claude", value="waiting-799"))
        logs = await _run_idle_watchdog_ticks(monkeypatch, state)
    finally:
        claude_runner._REQUEST_TO_SESSION.clear()
        claude_runner._PENDING_ASK_REQUESTS.clear()

    ticks = _ticks(logs)
    assert ticks
    assert all(t["log_level"] == "info" for t in ticks)
    assert all(t["pending_asks"] == 1 for t in ticks)


@pytest.mark.anyio
async def test_post_result_idle_armed_ticks_info_with_single_armed_edge(
    monkeypatch,
) -> None:
    claude_runner._REQUEST_TO_SESSION.clear()
    claude_runner._PENDING_ASK_REQUESTS.clear()
    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="armed-799"))
    state.result_received_at = time.monotonic()  # armed, far from timeout

    logs = await _run_idle_watchdog_ticks(monkeypatch, state)

    armed_edges = [lg for lg in logs if lg["event"] == "claude.post_result_idle.armed"]
    assert len(armed_edges) == 1
    assert armed_edges[0]["log_level"] == "info"
    assert armed_edges[0]["session_id"] == "armed-799"
    ticks = _ticks(logs)
    assert len(ticks) >= 2
    assert all(t["armed"] is True and t["log_level"] == "info" for t in ticks)
    # The edge precedes the first armed tick.
    assert logs.index(armed_edges[0]) < logs.index(ticks[0])


@pytest.mark.anyio
async def test_post_result_idle_live_mode_never_arms_or_ticks_info(
    monkeypatch,
) -> None:
    # #776: a live session's post-result idle is owned by the lifecycle.
    claude_runner._REQUEST_TO_SESSION.clear()
    claude_runner._PENDING_ASK_REQUESTS.clear()
    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="live-799"))
    state.live_mode = True
    state.result_received_at = time.monotonic()

    logs = await _run_idle_watchdog_ticks(monkeypatch, state)

    assert not any(lg["event"] == "claude.post_result_idle.armed" for lg in logs)
    assert not any(t["log_level"] == "info" for t in _ticks(logs))


def test_meta_line_renders_turn_complete_marker() -> None:
    """format_meta_line includes the `complete` hint when set on meta."""
    from untether.markdown import format_meta_line

    line = format_meta_line({"model": "sonnet", "complete": "✓ turn complete"})
    assert line is not None
    assert "✓ turn complete" in line


def test_meta_line_omits_complete_when_absent() -> None:
    """Absence of the `complete` key keeps the legacy footer shape."""
    from untether.markdown import format_meta_line

    line = format_meta_line({"model": "sonnet"})
    assert line is not None
    assert "✓ turn complete" not in line


def test_is_session_alive_reads_session_stdin_registry() -> None:
    """is_session_alive (#289) returns True iff session_id is in _SESSION_STDIN."""
    from untether.runners.claude import _SESSION_STDIN, is_session_alive

    sid = "test-session-289-alive"
    try:
        assert is_session_alive(sid) is False
        _SESSION_STDIN[sid] = object()  # any sentinel is enough — we test membership
        assert is_session_alive(sid) is True
    finally:
        _SESSION_STDIN.pop(sid, None)


def test_is_session_alive_unknown_session_returns_false() -> None:
    """Sessions never registered are not alive."""
    from untether.runners.claude import is_session_alive

    assert is_session_alive("session-that-was-never-spawned") is False


# ───── #289 — /loop and ScheduleWakeup observation ─────────────────────


def _seed_state_for_loop_observation(
    state: ClaudeStreamState, *, session_id: str = "sess-289"
) -> None:
    """Helper: set state.factory._resume so ``_observe_loop_tool_use`` can
    read the session_id without a full system.init flow."""
    state.factory._resume = ResumeToken(engine="claude", value=session_id)
    state.first_user_message_text = "user typed /loop check the deploy"


@pytest.mark.anyio
class TestLoopObservation:
    """Cover the new ``_observe_loop_tool_use`` /
    ``_observe_loop_tool_result`` helpers and the ``_loop_enabled_for_chat``
    gate.  Mirrors ``test_loop_scheduler.py`` cleanup conventions.
    """

    @pytest.fixture(autouse=True)
    def _cleanup(self):
        from untether import loop_scheduler

        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    @pytest.fixture
    def _enable_loop(self):
        """Toggle Loop mode ON via the per-chat run-options contextvar so
        the master gate inside the observer doesn't short-circuit."""
        from untether.runners.run_options import (
            EngineRunOptions,
            apply_run_options,
        )

        with apply_run_options(EngineRunOptions(loop_enabled=True)):
            yield

    @pytest.fixture
    def _disable_loop(self):
        """Toggle Loop mode OFF explicitly."""
        from untether.runners.run_options import (
            EngineRunOptions,
            apply_run_options,
        )

        with apply_run_options(EngineRunOptions(loop_enabled=False)):
            yield

    @pytest.fixture
    def _set_chat(self):
        """Push a chat_id into the run-context contextvar."""
        from untether.utils.paths import (
            reset_run_channel_id,
            set_run_channel_id,
        )

        token = set_run_channel_id(7777)
        try:
            yield 7777
        finally:
            reset_run_channel_id(token)

    @pytest.fixture
    async def _installed_scheduler(self):
        """Install loop_scheduler so observers can call register_*."""
        from untether import loop_scheduler

        async def _noop(*args, **kwargs):
            return None

        class _Transport:
            async def send(self, **_):
                return None

            async def edit(self, **_):
                return None

            async def delete(self, _ref):
                return None

        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop, _Transport(), 1)
            try:
                yield
            finally:
                tg.cancel_scope.cancel()

    @pytest.mark.usefixtures("_enable_loop", "_installed_scheduler")
    async def test_observer_skipped_when_chat_id_unset(self):
        """Without ``set_run_channel_id`` the observer must no-op."""
        from untether import loop_scheduler

        state = ClaudeStreamState()
        _seed_state_for_loop_observation(state)
        translate_claude_event(
            _decode_event(
                _make_tool_use_event(
                    "CronCreate",
                    "toolu_C1",
                    {"cron": "* * * * *", "prompt": "x", "recurring": True},
                )
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert loop_scheduler.active_count() == 0

    @pytest.mark.usefixtures("_disable_loop", "_set_chat", "_installed_scheduler")
    async def test_observer_skipped_when_toggle_off(self):
        """Loop mode OFF → no registration."""
        from untether import loop_scheduler

        state = ClaudeStreamState()
        _seed_state_for_loop_observation(state)
        translate_claude_event(
            _decode_event(
                _make_tool_use_event(
                    "CronCreate",
                    "toolu_C2",
                    {"cron": "* * * * *", "prompt": "ping", "recurring": True},
                )
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert loop_scheduler.active_count() == 0

    @pytest.mark.usefixtures("_enable_loop", "_set_chat", "_installed_scheduler")
    async def test_cron_create_registers_when_enabled(self):
        """CronCreate with toggle ON registers a recurring entry."""
        from untether import loop_scheduler

        state = ClaudeStreamState()
        _seed_state_for_loop_observation(state, session_id="sess-cron-on")
        translate_claude_event(
            _decode_event(
                _make_tool_use_event(
                    "CronCreate",
                    "toolu_C3",
                    {
                        "cron": "*/5 * * * *",
                        "prompt": "check the deploy",
                        "recurring": True,
                    },
                )
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert loop_scheduler.active_count() == 1
        pending = loop_scheduler.pending_for_chat(7777)
        assert len(pending) == 1
        assert pending[0].cron_expression == "*/5 * * * *"
        assert pending[0].prompt == "check the deploy"
        assert pending[0].recurring is True
        assert pending[0].resume_token == "sess-cron-on"

    @pytest.mark.usefixtures("_enable_loop", "_set_chat", "_installed_scheduler")
    @pytest.mark.parametrize("tool", ["CronCreate", "ScheduleWakeup"])
    async def test_loop_caps_come_from_config(self, monkeypatch, tool):
        """[loop] max_iterations / max_total_duration_hours / expiry_days
        reach the registered entry instead of the hardcoded 20/4/7."""
        from untether import loop_scheduler
        from untether import runners as untether_runners
        from untether.settings import LoopSettings

        settings = types.SimpleNamespace(
            loop=LoopSettings(
                enabled=True,
                max_iterations=5,
                max_total_duration_hours=2,
                expiry_days=3,
            )
        )
        monkeypatch.setattr(
            untether_runners.claude,
            "load_settings_if_exists",
            lambda: (settings, Path("untether.toml")),
        )
        state = ClaudeStreamState()
        _seed_state_for_loop_observation(state, session_id="sess-caps")
        tool_input = (
            {"cron": "*/5 * * * *", "prompt": "poll", "recurring": True}
            if tool == "CronCreate"
            else {"delaySeconds": 3600, "prompt": "check"}
        )
        translate_claude_event(
            _decode_event(_make_tool_use_event(tool, "toolu_caps", tool_input)),
            title="claude",
            state=state,
            factory=state.factory,
        )
        pending = loop_scheduler.pending_for_chat(7777)
        assert len(pending) == 1
        assert pending[0].max_iterations == 5
        assert pending[0].max_total_duration_hours == 2
        assert pending[0].expires_at_wallclock - time.time() == pytest.approx(
            3 * 86_400, abs=60
        )

    @pytest.mark.usefixtures("_enable_loop", "_set_chat", "_installed_scheduler")
    async def test_cron_create_uses_cron_field_not_cron_expression(self):
        """Probe 5: input field is ``cron`` — fallback aliases shouldn't
        override the canonical name."""
        from untether import loop_scheduler

        state = ClaudeStreamState()
        _seed_state_for_loop_observation(state)
        translate_claude_event(
            _decode_event(
                _make_tool_use_event(
                    "CronCreate",
                    "toolu_C4",
                    {
                        "cron": "0 * * * *",
                        "cron_expression": "* * * * *",  # legacy alias — should be ignored
                        "prompt": "y",
                        "recurring": True,
                    },
                )
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        pending = loop_scheduler.pending_for_chat(7777)
        assert len(pending) == 1
        assert pending[0].cron_expression == "0 * * * *"

    @pytest.mark.usefixtures("_enable_loop", "_set_chat", "_installed_scheduler")
    async def test_cron_create_skipped_when_prompt_missing(self):
        """Defensive: missing prompt field → no registration."""
        from untether import loop_scheduler

        state = ClaudeStreamState()
        _seed_state_for_loop_observation(state)
        translate_claude_event(
            _decode_event(
                _make_tool_use_event(
                    "CronCreate",
                    "toolu_C5",
                    {"cron": "* * * * *", "recurring": True},
                )
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert loop_scheduler.active_count() == 0

    @pytest.mark.usefixtures("_enable_loop", "_set_chat", "_installed_scheduler")
    async def test_schedule_wakeup_registers_when_above_threshold(self):
        """Long ScheduleWakeup → register Untether-side timer."""
        from untether import loop_scheduler

        state = ClaudeStreamState()
        _seed_state_for_loop_observation(state)
        # 3600s > default inline_threshold_seconds=300 — should register.
        translate_claude_event(
            _decode_event(
                _make_tool_use_event(
                    "ScheduleWakeup",
                    "toolu_W1",
                    {
                        "delaySeconds": 3600,
                        "reason": "long-poll",
                        "prompt": "check progress",
                    },
                )
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        pending = loop_scheduler.pending_for_chat(7777)
        assert len(pending) == 1
        assert pending[0].kind == "wakeup"
        assert pending[0].delay_seconds == 3600.0

    @pytest.mark.usefixtures("_set_chat", "_installed_scheduler")
    @pytest.mark.parametrize("trigger", ["webhook:gh", "cron:nightly"])
    @pytest.mark.parametrize(
        ("tool", "tool_input"),
        [
            ("CronCreate", {"cron": "*/5 * * * *", "prompt": "x", "recurring": True}),
            ("ScheduleWakeup", {"delaySeconds": 3600, "prompt": "x"}),
        ],
    )
    async def test_unattended_run_registers_nothing(self, trigger, tool, tool_input):
        """#1576: a cron / webhook run with Loop mode on registers no loop:
        the fires would drop the trigger's provenance and run attended."""
        from untether import loop_scheduler
        from untether.runners.run_options import EngineRunOptions, apply_run_options

        state = ClaudeStreamState()
        _seed_state_for_loop_observation(state)
        with apply_run_options(
            EngineRunOptions(loop_enabled=True, unattended_trigger=trigger)
        ):
            translate_claude_event(
                _decode_event(_make_tool_use_event(tool, "toolu_U1", tool_input)),
                title="claude",
                state=state,
                factory=state.factory,
            )
        assert loop_scheduler.active_count() == 0

    @pytest.fixture
    def _set_thread(self):
        """Push a run thread (forum topic) into the run-context contextvar."""
        from untether.utils.paths import reset_run_thread_id, set_run_thread_id

        token = set_run_thread_id(10)
        try:
            yield 10
        finally:
            reset_run_thread_id(token)

    @pytest.mark.usefixtures(
        "_enable_loop", "_set_chat", "_set_thread", "_installed_scheduler"
    )
    async def test_826_cron_registration_records_run_thread(self):
        """#826: a CronCreate inside a run in topic 10 records thread 10, so a
        /new in another topic leaves it alone and fires land back in topic 10."""
        from untether import loop_scheduler

        state = ClaudeStreamState()
        _seed_state_for_loop_observation(state, session_id="sess-cron-t10")
        translate_claude_event(
            _decode_event(
                _make_tool_use_event(
                    "CronCreate",
                    "toolu_T10",
                    {"cron": "*/5 * * * *", "prompt": "poll", "recurring": True},
                )
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        translate_claude_event(
            _decode_event(
                _make_tool_use_event(
                    "ScheduleWakeup",
                    "toolu_T10W",
                    {"delaySeconds": 3600, "prompt": "check later"},
                )
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        pending = loop_scheduler.pending_for_chat(7777)
        assert {(e.kind, e.thread_id) for e in pending} == {
            ("cron", 10),
            ("wakeup", 10),
        }

    @pytest.mark.usefixtures("_enable_loop", "_set_chat", "_installed_scheduler")
    async def test_826_registration_without_run_thread_is_general(self):
        """No run thread (General / non-topic chat) → ``thread_id=None``."""
        from untether import loop_scheduler

        state = ClaudeStreamState()
        _seed_state_for_loop_observation(state, session_id="sess-cron-gen")
        translate_claude_event(
            _decode_event(
                _make_tool_use_event(
                    "CronCreate",
                    "toolu_GEN",
                    {"cron": "*/5 * * * *", "prompt": "poll", "recurring": True},
                )
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert [e.thread_id for e in loop_scheduler.pending_for_chat(7777)] == [None]

    @pytest.mark.usefixtures("_enable_loop", "_set_chat", "_installed_scheduler")
    async def test_schedule_wakeup_skipped_when_below_threshold(self):
        """Short waits stay rendered live by the rc8 countdown — no
        Untether-side timer."""
        from untether import loop_scheduler

        state = ClaudeStreamState()
        _seed_state_for_loop_observation(state)
        translate_claude_event(
            _decode_event(
                _make_tool_use_event(
                    "ScheduleWakeup",
                    "toolu_W2",
                    {"delaySeconds": 60, "prompt": "x"},
                )
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert loop_scheduler.active_count() == 0
        # rc8 countdown (live_wakeups) still populated by
        # _register_background_handle, regardless of loop observation.
        assert "toolu_W2" in state.live_wakeups

    @pytest.mark.usefixtures("_enable_loop", "_set_chat", "_installed_scheduler")
    async def test_cron_delete_cancels_matching_entry(self):
        """CronDelete with the upstream ID cancels the matching entry."""
        from untether import loop_scheduler

        state = ClaudeStreamState()
        _seed_state_for_loop_observation(state)
        # Register an entry, then bind upstream ID, then delete.
        translate_claude_event(
            _decode_event(
                _make_tool_use_event(
                    "CronCreate",
                    "toolu_CD1",
                    {"cron": "* * * * *", "prompt": "x", "recurring": True},
                )
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        # tool_result with upstream ID
        result = _make_tool_result_event("toolu_CD1")
        result["message"]["content"][0]["content"] = (
            "Scheduled recurring job abcdef12 (Every minute). Session-only ..."
        )
        translate_claude_event(
            _decode_event(result),
            title="claude",
            state=state,
            factory=state.factory,
        )
        # Now CronDelete that ID
        translate_claude_event(
            _decode_event(
                _make_tool_use_event("CronDelete", "toolu_CD2", {"id": "abcdef12"})
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert loop_scheduler.active_count() == 0

    @pytest.mark.usefixtures("_enable_loop", "_set_chat", "_installed_scheduler")
    async def test_tool_result_binds_upstream_cron_id(self):
        """``_observe_loop_tool_result`` parses the result text and binds
        the 8-char upstream ID via :func:`bind_upstream_id`."""
        from untether import loop_scheduler

        state = ClaudeStreamState()
        _seed_state_for_loop_observation(state)
        translate_claude_event(
            _decode_event(
                _make_tool_use_event(
                    "CronCreate",
                    "toolu_BU1",
                    {"cron": "* * * * *", "prompt": "x", "recurring": True},
                )
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        result = _make_tool_result_event("toolu_BU1")
        result["message"]["content"][0]["content"] = (
            "Scheduled recurring job 12345678 (Every minute). Session-only ..."
        )
        translate_claude_event(
            _decode_event(result),
            title="claude",
            state=state,
            factory=state.factory,
        )
        # The entry now has upstream_cron_id bound — cancel_by_upstream_id
        # must succeed.
        assert loop_scheduler.cancel_by_upstream_id("12345678") is True

    @pytest.mark.parametrize("structured", [True, False])
    @pytest.mark.parametrize("then", ["delete", "list", "fire"])
    @pytest.mark.usefixtures("_enable_loop", "_set_chat", "_installed_scheduler")
    async def test_1773_one_off_job_of_cli_2_1_358(self, structured: bool, then: str):
        """A one-off is a "task" in the CLI's text, so its id was never bound: it
        ran twice, and after a CronDelete. The frames' real wording and fields."""
        from untether import loop_scheduler

        state = ClaudeStreamState()
        _seed_state_for_loop_observation(state)

        def call(name: str, tool_id: str, args: dict, text: str, result: dict) -> None:
            frame = _make_tool_result_event(tool_id)
            frame["message"]["content"][0]["content"] = text
            if structured:
                frame["tool_use_result"] = result
            for raw in (_make_tool_use_event(name, tool_id, args), frame):
                translate_claude_event(
                    _decode_event(raw),
                    title="claude",
                    state=state,
                    factory=state.factory,
                )

        schedule = "46 18 26 12 *"
        call(
            "CronCreate",
            "toolu_1",
            {"cron": schedule, "prompt": "REMIND", "recurring": False},
            f"Scheduled one-shot task 6958701f ({schedule}). Next run: Dec 26 6:46pm."
            " Session-only (not written to disk, dies when Claude exits). It will"
            " fire once then auto-delete.",
            {"id": "6958701f", "humanSchedule": schedule, "recurring": False},
        )
        (entry,) = loop_scheduler._PENDING_BY_TOKEN.values()
        assert entry.upstream_cron_id == "6958701f"
        if then == "delete":
            text = "Cancelled job 6958701f."
            call("CronDelete", "toolu_2", {"id": "6958701f"}, text, {"id": "6958701f"})
        elif then == "list":  # changes nothing (text: after a recurring sample)
            text = f"6958701f — {schedule} [session-only], next run 6:46pm: REMIND"
            call("CronList", "toolu_2", {}, text, {"jobs": [{"id": "6958701f"}]})
        else:
            entry.fire_at_wallclock = time.time()
            state.turn_open = False
            _wake_turn(state)
        assert loop_scheduler.active_count() == (then == "list")

    @pytest.mark.usefixtures("_enable_loop", "_set_chat", "_installed_scheduler")
    async def test_1773_a_job_whose_id_cannot_be_read_is_logged(self):
        from structlog.testing import capture_logs

        state = ClaudeStreamState()
        _seed_state_for_loop_observation(state)
        args = {"cron": "* * * * *", "prompt": "x", "recurring": False}
        result = _make_tool_result_event("toolu_1")
        result["message"]["content"][0]["content"] = "Will do."
        with capture_logs() as logs:
            for raw in (_make_tool_use_event("CronCreate", "toolu_1", args), result):
                translate_claude_event(
                    _decode_event(raw),
                    title="claude",
                    state=state,
                    factory=state.factory,
                )
        events = [e["event"] for e in logs]
        assert events.count("loop.observe.cron_id_missing") == 1

    @pytest.mark.usefixtures("_set_chat")
    async def test_loop_enabled_for_chat_run_options_overrides_global(self):
        """Per-chat run option True overrides global config False (the
        common case — user enables Loop mode in their chat)."""
        from untether.runners.claude import _loop_enabled_for_chat
        from untether.runners.run_options import (
            EngineRunOptions,
            apply_run_options,
        )

        with apply_run_options(EngineRunOptions(loop_enabled=True)):
            assert _loop_enabled_for_chat(7777) is True
        with apply_run_options(EngineRunOptions(loop_enabled=False)):
            assert _loop_enabled_for_chat(7777) is False
        # No run options at all → fall back to global ([loop] enabled,
        # default False).  Use a real options=None context to verify.
        from untether.runners.run_options import (
            reset_run_options,
            set_run_options,
        )

        token = set_run_options(None)
        try:
            assert _loop_enabled_for_chat(7777) is False
        finally:
            reset_run_options(token)


def test_first_user_message_text_captured_in_new_state() -> None:
    """new_state should snapshot the prompt for sentinel-fallback later."""
    runner = ClaudeRunner(
        claude_cmd="claude",
        model=None,
        permission_mode=None,
        allowed_tools=[],
        extra_args=[],
        dangerously_skip_permissions=False,
        use_api_billing=None,
        session_title=None,
    )
    state = runner.new_state("user typed /loop X", None)
    assert state.first_user_message_text == "user typed /loop X"


# ===========================================================================
# #333 — post-result hang fix (Tier 1 watchdog subcountdown + Tier 3 limbo)
# ===========================================================================


class _FakeProc:
    """Minimal anyio.Process stand-in for subcountdown tests.

    Setting ``returncode`` to a non-None value simulates subprocess exit.
    """

    def __init__(self, pid: int = 99999, returncode: int | None = None):
        self.pid = pid
        self.returncode: int | None = returncode


class _RecordingLogger:
    """Capture structlog-style log events for assertions."""

    def __init__(self) -> None:
        self.records: list[tuple[str, str, dict]] = []  # (level, event, kwargs)

    def _record(self, level: str, *args: object, **kwargs: object) -> None:
        event = str(args[0]) if args else kwargs.get("event", "")
        self.records.append((level, str(event), dict(kwargs)))

    def info(self, *a: object, **k: object) -> None:
        self._record("info", *a, **k)

    def warning(self, *a: object, **k: object) -> None:
        self._record("warning", *a, **k)

    def debug(self, *a: object, **k: object) -> None:
        self._record("debug", *a, **k)

    def error(self, *a: object, **k: object) -> None:
        self._record("error", *a, **k)

    def events(self, level: str | None = None) -> list[str]:
        return [e for lvl, e, _ in self.records if level is None or lvl == level]


@pytest.mark.anyio
async def test_333_reader_done_but_alive_triggers_subcountdown(monkeypatch) -> None:
    """#333 Tier 1: when reader_done fires while subprocess is still alive,
    the watchdog must enter the subcountdown instead of returning early."""
    import anyio

    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = ClaudeRunner(claude_cmd="claude")
    # Speed up the subcountdown poll loop and SIGTERM grace for tests.
    runner._subcountdown_poll_interval_s = 0.02
    runner._subcountdown_limbo_detect_threshold_s = 0.05
    runner._subcountdown_sigterm_grace_s = 0.1
    runner._subcountdown_sigterm_grace_poll_s = 0.02

    state = ClaudeStreamState()
    state.factory.started(
        ResumeToken(engine="claude", value="sub-sess-1"),
    )
    state.result_received_at = time.monotonic() - 0.5
    stream = JsonlStreamState(expected_session=None)

    proc = _FakeProc(pid=42424, returncode=None)
    killed_signals: list[int] = []

    def _fake_killpg(pgid: int, sig: int) -> None:
        killed_signals.append(sig)
        # Simulate SIGTERM not stopping the process (so SIGKILL follows).
        if sig == signal.SIGKILL:
            proc.returncode = -9

    monkeypatch.setattr("os.killpg", _fake_killpg)
    # #590: signal_pid_group snapshots real /proc descendants before
    # signalling — neutralise it so tests never touch live processes.
    monkeypatch.setattr("untether.utils.subprocess.find_descendants", lambda pid: [])

    logger = _RecordingLogger()
    reader_done = anyio.Event()

    # Pre-fire reader_done so the entry check sees it and hands off to the
    # subcountdown immediately.
    reader_done.set()

    class FakeStdin:
        async def aclose(self) -> None:
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            runner._post_result_idle_watchdog,
            state,
            FakeStdin(),
            reader_done,
            logger,
            0.1,  # 100 ms timeout — short enough for real-time test
            proc,
            stream,
        )
        # Wait for the subcountdown to fire SIGTERM (or until timeout).
        with anyio.move_on_after(3.0):
            while signal.SIGKILL not in killed_signals:
                await anyio.sleep(0.02)
        tg.cancel_scope.cancel()

    events = logger.events()
    assert "claude.post_result_idle.reader_done_but_alive" in events
    assert signal.SIGTERM in killed_signals
    assert signal.SIGKILL in killed_signals  # SIGTERM didn't stop our fake proc
    exit_reasons = [
        kw.get("reason")
        for lvl, e, kw in logger.records
        if e == "claude.post_result_idle.task_exited"
    ]
    assert "reader_done_but_alive_timeout" in exit_reasons


@pytest.mark.anyio
async def test_333_subprocess_exits_during_subcountdown(monkeypatch) -> None:
    """#333 Tier 1: if the subprocess exits naturally during the subcountdown,
    the watchdog records `subprocess_exited_during_subcountdown` and does NOT
    SIGTERM."""
    import anyio

    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = ClaudeRunner(claude_cmd="claude")
    runner._subcountdown_poll_interval_s = 0.02

    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="sub-sess-2"))
    state.result_received_at = time.monotonic() - 0.5
    stream = JsonlStreamState(expected_session=None)

    proc = _FakeProc(pid=42425, returncode=None)
    killed_signals: list[int] = []

    monkeypatch.setattr("os.killpg", lambda pgid, sig: killed_signals.append(sig))
    # #590: signal_pid_group snapshots real /proc descendants before
    # signalling — neutralise it so tests never touch live processes.
    monkeypatch.setattr("untether.utils.subprocess.find_descendants", lambda pid: [])

    logger = _RecordingLogger()
    reader_done = anyio.Event()
    reader_done.set()

    class FakeStdin:
        async def aclose(self) -> None:
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            runner._post_result_idle_watchdog,
            state,
            FakeStdin(),
            reader_done,
            logger,
            5.0,  # plenty of time — subprocess should exit first
            proc,
            stream,
        )
        # Wait for the subcountdown to begin, then simulate subprocess exit.
        await anyio.sleep(0.1)
        proc.returncode = 0
        # Wait for the watchdog to notice and record the exit reason.
        with anyio.move_on_after(2.0):
            while not any(
                e == "claude.post_result_idle.task_exited" for _, e, _ in logger.records
            ):
                await anyio.sleep(0.02)
        tg.cancel_scope.cancel()

    assert killed_signals == []
    exit_reasons = [
        kw.get("reason")
        for lvl, e, kw in logger.records
        if e == "claude.post_result_idle.task_exited"
    ]
    assert "subprocess_exited_during_subcountdown" in exit_reasons


@pytest.mark.anyio
async def test_333_subcountdown_defers_on_pending_request(monkeypatch) -> None:
    """#333 Tier 1: if pending control_request appears, subcountdown re-arms
    instead of SIGTERMing (mirrors _post_result_idle_watchdog's deferred
    re-arm)."""
    import anyio

    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )

    sid = "sub-sess-3"
    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()
    _REQUEST_TO_SESSION["req_x"] = sid
    try:
        runner = ClaudeRunner(claude_cmd="claude")
        runner._subcountdown_poll_interval_s = 0.02

        state = ClaudeStreamState()
        state.factory.started(ResumeToken(engine="claude", value=sid))
        state.result_received_at = time.monotonic() - 0.5
        stream = JsonlStreamState(expected_session=None)

        proc = _FakeProc(pid=42426, returncode=None)
        killed_signals: list[int] = []

        monkeypatch.setattr("os.killpg", lambda pgid, sig: killed_signals.append(sig))
        # #590: signal_pid_group snapshots real /proc descendants before
        # signalling — neutralise it so tests never touch live processes.
        monkeypatch.setattr(
            "untether.utils.subprocess.find_descendants", lambda pid: []
        )

        logger = _RecordingLogger()
        reader_done = anyio.Event()
        reader_done.set()

        class FakeStdin:
            async def aclose(self) -> None:
                pass

        async with anyio.create_task_group() as tg:
            tg.start_soon(
                runner._post_result_idle_watchdog,
                state,
                FakeStdin(),
                reader_done,
                logger,
                0.05,  # tiny timeout — would normally trigger SIGTERM fast
                proc,
                stream,
            )
            # Let several poll cycles run. Each tick should see the pending
            # request and defer rather than fire SIGTERM.
            await anyio.sleep(0.4)
            tg.cancel_scope.cancel()

        assert killed_signals == [], (
            "watchdog must defer SIGTERM while a control_request is pending"
        )
        deferred = [
            e
            for lvl, e, kw in logger.records
            if e == "claude.post_result_idle.subcountdown_deferred"
        ]
        assert deferred, "expected subcountdown_deferred log to fire"
    finally:
        _REQUEST_TO_SESSION.clear()
        _PENDING_ASK_REQUESTS.clear()


@pytest.mark.anyio
async def test_333_lifecycle_state_transitions_logged(monkeypatch) -> None:
    """Task 4a: subprocess.state.* transitions emitted in the expected order
    when the subcountdown fires."""
    import anyio

    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = ClaudeRunner(claude_cmd="claude")
    runner._subcountdown_poll_interval_s = 0.02
    runner._subcountdown_sigterm_grace_s = 0.1
    runner._subcountdown_sigterm_grace_poll_s = 0.02

    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="state-sess"))
    state.result_received_at = time.monotonic() - 0.5
    stream = JsonlStreamState(expected_session=None)
    assert stream.lifecycle_state == "spawned"

    proc = _FakeProc(pid=42427, returncode=None)

    def _fake_killpg(pgid: int, sig: int) -> None:
        if sig == signal.SIGTERM:
            proc.returncode = -15  # exit on SIGTERM

    monkeypatch.setattr("os.killpg", _fake_killpg)
    # #590: signal_pid_group snapshots real /proc descendants before
    # signalling — neutralise it so tests never touch live processes.
    monkeypatch.setattr("untether.utils.subprocess.find_descendants", lambda pid: [])

    logger = _RecordingLogger()
    reader_done = anyio.Event()
    reader_done.set()

    class FakeStdin:
        async def aclose(self) -> None:
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            runner._post_result_idle_watchdog,
            state,
            FakeStdin(),
            reader_done,
            logger,
            0.1,
            proc,
            stream,
        )
        with anyio.move_on_after(3.0):
            while stream.lifecycle_state != "exited":
                await anyio.sleep(0.02)
        tg.cancel_scope.cancel()

    state_events = [e for e in logger.events() if e.startswith("subprocess.state.")]
    assert "subprocess.state.reader_eof" in state_events
    assert "subprocess.state.subcountdown" in state_events
    assert "subprocess.state.sigterm_sent" in state_events
    assert "subprocess.state.exited" in state_events
    # Final lifecycle_state reflects the last transition.
    assert stream.lifecycle_state == "exited"


# ===========================================================================
# #632 (W2) — forced-teardown quarantine record + honour on next message
# ===========================================================================


@pytest.mark.anyio
async def test_632_forced_teardown_after_result_quarantines(
    monkeypatch, tmp_path
) -> None:
    """#632 (W2): a subprocess force-killed AFTER it already emitted a valid
    result may have a dangling upstream turn — the SIGTERM site must
    quarantine the session id so the next message never resumes it."""
    import anyio

    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )
    from untether.session_quarantine import QuarantineStore, set_quarantine_store

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    store = QuarantineStore(path=tmp_path / "session_quarantine.json")
    set_quarantine_store(store)
    try:
        runner = ClaudeRunner(claude_cmd="claude")
        runner._subcountdown_poll_interval_s = 0.02
        runner._subcountdown_limbo_detect_threshold_s = 0.05
        runner._subcountdown_sigterm_grace_s = 0.1
        runner._subcountdown_sigterm_grace_poll_s = 0.02

        state = ClaudeStreamState()
        state.factory.started(ResumeToken(engine="claude", value="sub-sess-q1"))
        state.result_received_at = time.monotonic() - 0.5
        stream = JsonlStreamState(expected_session=None)
        stream.did_emit_completed = True  # the process produced a result

        proc = _FakeProc(pid=62424, returncode=None)

        def _fake_killpg(pgid: int, sig: int) -> None:
            if sig == signal.SIGTERM:
                proc.returncode = -15  # clean stop, no SIGKILL follow-up

        monkeypatch.setattr("os.killpg", _fake_killpg)
        # #590: signal_pid_group snapshots real /proc descendants before
        # signalling — neutralise it so tests never touch live processes.
        monkeypatch.setattr(
            "untether.utils.subprocess.find_descendants", lambda pid: []
        )

        logger = _RecordingLogger()
        reader_done = anyio.Event()
        reader_done.set()

        class FakeStdin:
            async def aclose(self) -> None:
                pass

        async with anyio.create_task_group() as tg:
            tg.start_soon(
                runner._post_result_idle_watchdog,
                state,
                FakeStdin(),
                reader_done,
                logger,
                0.1,
                proc,
                stream,
            )
            with anyio.move_on_after(3.0):
                while stream.lifecycle_state != "exited":
                    await anyio.sleep(0.02)
            tg.cancel_scope.cancel()

        assert store.is_quarantined("claude", "sub-sess-q1") is True
        sigterm_records = [
            kw
            for lvl, e, kw in logger.records
            if e == "claude.post_result_idle.sigterm_after_timeout"
        ]
        assert sigterm_records, "expected sigterm_after_timeout to fire"
        assert sigterm_records[0]["quarantined"] is True
        # #631 (W5-diag): the stream itself records that a forced teardown
        # happened, so a LATER runner.empty_result diagnostic (in the
        # bridge) can surface it.
        assert stream.sigterm_sent is True
    finally:
        set_quarantine_store(None)
        _REQUEST_TO_SESSION.clear()
        _PENDING_ASK_REQUESTS.clear()


@pytest.mark.anyio
async def test_632_forced_teardown_without_result_does_not_quarantine(
    monkeypatch, tmp_path
) -> None:
    """#632 (W2): a process force-killed BEFORE it ever emitted a result is
    the watchdog's normal (non-poisoned) kill path — must NOT quarantine."""
    import anyio

    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )
    from untether.session_quarantine import QuarantineStore, set_quarantine_store

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    store = QuarantineStore(path=tmp_path / "session_quarantine.json")
    set_quarantine_store(store)
    try:
        runner = ClaudeRunner(claude_cmd="claude")
        runner._subcountdown_poll_interval_s = 0.02
        runner._subcountdown_limbo_detect_threshold_s = 0.05
        runner._subcountdown_sigterm_grace_s = 0.1
        runner._subcountdown_sigterm_grace_poll_s = 0.02

        state = ClaudeStreamState()
        state.factory.started(ResumeToken(engine="claude", value="sub-sess-q2"))
        state.result_received_at = time.monotonic() - 0.5
        stream = JsonlStreamState(expected_session=None)
        assert stream.did_emit_completed is False  # no result was ever emitted

        proc = _FakeProc(pid=62425, returncode=None)

        def _fake_killpg(pgid: int, sig: int) -> None:
            if sig == signal.SIGTERM:
                proc.returncode = -15

        monkeypatch.setattr("os.killpg", _fake_killpg)
        monkeypatch.setattr(
            "untether.utils.subprocess.find_descendants", lambda pid: []
        )

        logger = _RecordingLogger()
        reader_done = anyio.Event()
        reader_done.set()

        class FakeStdin:
            async def aclose(self) -> None:
                pass

        async with anyio.create_task_group() as tg:
            tg.start_soon(
                runner._post_result_idle_watchdog,
                state,
                FakeStdin(),
                reader_done,
                logger,
                0.1,
                proc,
                stream,
            )
            with anyio.move_on_after(3.0):
                while stream.lifecycle_state != "exited":
                    await anyio.sleep(0.02)
            tg.cancel_scope.cancel()

        assert store.is_quarantined("claude", "sub-sess-q2") is False
        sigterm_records = [
            kw
            for lvl, e, kw in logger.records
            if e == "claude.post_result_idle.sigterm_after_timeout"
        ]
        assert sigterm_records, "expected sigterm_after_timeout to fire"
        assert sigterm_records[0]["quarantined"] is False
    finally:
        set_quarantine_store(None)
        _REQUEST_TO_SESSION.clear()
        _PENDING_ASK_REQUESTS.clear()


@pytest.mark.anyio
async def test_632_forced_teardown_flag_off_does_not_quarantine(
    monkeypatch, tmp_path
) -> None:
    """#632 (W2): `quarantine_on_forced_teardown = False` disables the
    marker even when the process already produced a result."""
    import anyio

    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )
    from untether.session_quarantine import QuarantineStore, set_quarantine_store
    from untether.settings import AutoContinueSettings

    class _Fake:
        auto_continue = AutoContinueSettings(quarantine_on_forced_teardown=False)

    monkeypatch.setattr(
        claude_runner,
        "load_settings_if_exists",
        lambda: (_Fake(), tmp_path / "untether.toml"),
    )

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    store = QuarantineStore(path=tmp_path / "session_quarantine.json")
    set_quarantine_store(store)
    try:
        runner = ClaudeRunner(claude_cmd="claude")
        runner._subcountdown_poll_interval_s = 0.02
        runner._subcountdown_limbo_detect_threshold_s = 0.05
        runner._subcountdown_sigterm_grace_s = 0.1
        runner._subcountdown_sigterm_grace_poll_s = 0.02

        state = ClaudeStreamState()
        state.factory.started(ResumeToken(engine="claude", value="sub-sess-q3"))
        state.result_received_at = time.monotonic() - 0.5
        stream = JsonlStreamState(expected_session=None)
        stream.did_emit_completed = True  # the process produced a result

        proc = _FakeProc(pid=62426, returncode=None)

        def _fake_killpg(pgid: int, sig: int) -> None:
            if sig == signal.SIGTERM:
                proc.returncode = -15

        monkeypatch.setattr("os.killpg", _fake_killpg)
        monkeypatch.setattr(
            "untether.utils.subprocess.find_descendants", lambda pid: []
        )

        logger = _RecordingLogger()
        reader_done = anyio.Event()
        reader_done.set()

        class FakeStdin:
            async def aclose(self) -> None:
                pass

        async with anyio.create_task_group() as tg:
            tg.start_soon(
                runner._post_result_idle_watchdog,
                state,
                FakeStdin(),
                reader_done,
                logger,
                0.1,
                proc,
                stream,
            )
            with anyio.move_on_after(3.0):
                while stream.lifecycle_state != "exited":
                    await anyio.sleep(0.02)
            tg.cancel_scope.cancel()

        assert store.is_quarantined("claude", "sub-sess-q3") is False
        sigterm_records = [
            kw
            for lvl, e, kw in logger.records
            if e == "claude.post_result_idle.sigterm_after_timeout"
        ]
        assert sigterm_records, "expected sigterm_after_timeout to fire"
        assert sigterm_records[0]["quarantined"] is False
    finally:
        set_quarantine_store(None)
        _REQUEST_TO_SESSION.clear()
        _PENDING_ASK_REQUESTS.clear()


# ===========================================================================
# #591 — post-result limbo grace (short-circuit the subcountdown when the
# session is fully quiescent)
# ===========================================================================


@pytest.mark.anyio
async def test_591_limbo_grace_short_circuits_subcountdown(monkeypatch) -> None:
    """With no pending requests/asks and no live background work, the
    subcountdown SIGTERMs after ``limbo_grace_s`` instead of waiting the
    full ``timeout_s``."""
    import anyio

    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = ClaudeRunner(claude_cmd="claude")
    runner._subcountdown_poll_interval_s = 0.02
    runner._subcountdown_limbo_detect_threshold_s = 0.05
    runner._subcountdown_sigterm_grace_s = 0.1
    runner._subcountdown_sigterm_grace_poll_s = 0.02

    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="grace-sess-1"))
    state.result_received_at = time.monotonic() - 0.5
    stream = JsonlStreamState(expected_session=None)

    proc = _FakeProc(pid=52424, returncode=None)
    killed_signals: list[int] = []

    def _fake_killpg(pgid: int, sig: int) -> None:
        killed_signals.append(sig)
        # SIGTERM stops the fake process cleanly.
        proc.returncode = -15

    monkeypatch.setattr("os.killpg", _fake_killpg)
    # #590: signal_pid_group snapshots real /proc descendants before
    # signalling — neutralise it so tests never touch live processes.
    monkeypatch.setattr("untether.utils.subprocess.find_descendants", lambda pid: [])

    logger = _RecordingLogger()
    reader_done = anyio.Event()
    reader_done.set()

    class FakeStdin:
        async def aclose(self) -> None:
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            runner._post_result_idle_watchdog,
            state,
            FakeStdin(),
            reader_done,
            logger,
            30.0,  # full timeout — far beyond the test's patience
            proc,
            stream,
            0.1,  # limbo_grace_s — the short-circuit under test
        )
        with anyio.move_on_after(3.0):
            while signal.SIGTERM not in killed_signals:
                await anyio.sleep(0.02)
        tg.cancel_scope.cancel()

    assert signal.SIGTERM in killed_signals, (
        "grace should have fired SIGTERM long before the 30s timeout"
    )
    sigterm_logs = [
        kw
        for lvl, e, kw in logger.records
        if e == "claude.post_result_idle.sigterm_after_timeout"
    ]
    assert sigterm_logs and sigterm_logs[0].get("limbo_grace_applied") is True


@pytest.mark.anyio
async def test_591_limbo_grace_deferred_by_live_background_work(monkeypatch) -> None:
    """Live background work (e.g. a pending ScheduleWakeup with a future
    deadline) keeps the full timeout — the grace must not strand a wakeup
    that is still due to fire."""
    import anyio

    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = ClaudeRunner(claude_cmd="claude")
    runner._subcountdown_poll_interval_s = 0.02

    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="grace-sess-2"))
    state.result_received_at = time.monotonic() - 0.5
    # A live wakeup with a far-future deadline = live background work.
    state.live_wakeups["toolu_grace"] = time.monotonic() + 3600.0
    stream = JsonlStreamState(expected_session=None)

    proc = _FakeProc(pid=52425, returncode=None)
    killed_signals: list[int] = []
    monkeypatch.setattr("os.killpg", lambda pgid, sig: killed_signals.append(sig))
    # #590: signal_pid_group snapshots real /proc descendants before
    # signalling — neutralise it so tests never touch live processes.
    monkeypatch.setattr("untether.utils.subprocess.find_descendants", lambda pid: [])

    logger = _RecordingLogger()
    reader_done = anyio.Event()
    reader_done.set()

    class FakeStdin:
        async def aclose(self) -> None:
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            runner._post_result_idle_watchdog,
            state,
            FakeStdin(),
            reader_done,
            logger,
            30.0,
            proc,
            stream,
            0.05,  # grace much shorter than the observation window below
        )
        await anyio.sleep(0.5)
        tg.cancel_scope.cancel()

    assert killed_signals == [], "grace must not fire while background work is live"


@pytest.mark.anyio
async def test_655_limbo_grace_deferred_by_cpu_active(monkeypatch) -> None:
    """A post-result process that is demonstrably busy (rising CPU counters)
    but has NO registered background handles must not be reaped at the limbo
    grace — `not live_bg` alone is not quiescence (#655). It falls through to
    the full ``timeout_s`` instead."""
    import anyio

    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )
    from untether.utils.proc_diag import ProcessDiag

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = ClaudeRunner(claude_cmd="claude")
    runner._subcountdown_poll_interval_s = 0.02
    runner._subcountdown_limbo_detect_threshold_s = 0.05
    runner._subcountdown_sigterm_grace_s = 0.1
    runner._subcountdown_sigterm_grace_poll_s = 0.02

    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="grace-sess-655a"))
    state.result_received_at = time.monotonic() - 0.5
    # No live_bg_agents / live_bg_bashes / live_wakeups — live_bg stays False.
    stream = JsonlStreamState(expected_session=None)

    proc = _FakeProc(pid=52427, returncode=None)
    killed_signals: list[int] = []
    monkeypatch.setattr("os.killpg", lambda pgid, sig: killed_signals.append(sig))
    # #590: signal_pid_group snapshots real /proc descendants before
    # signalling — neutralise it so tests never touch live processes.
    monkeypatch.setattr("untether.utils.subprocess.find_descendants", lambda pid: [])

    # Monotonically rising CPU counters: is_cpu_active / is_tree_cpu_active
    # become True from the second poll onward (first poll has no prev_diag
    # and yields None — the tri-state the gate must tolerate).
    calls = {"n": 0}

    def _fake_diag(pid: int) -> ProcessDiag:
        calls["n"] += 1
        ticks = calls["n"] * 10
        return ProcessDiag(
            pid=pid,
            alive=True,
            cpu_utime=ticks,
            cpu_stime=0,
            tree_cpu_utime=ticks,
            tree_cpu_stime=0,
        )

    monkeypatch.setattr("untether.utils.proc_diag.collect_proc_diag", _fake_diag)

    logger = _RecordingLogger()
    reader_done = anyio.Event()
    reader_done.set()

    class FakeStdin:
        async def aclose(self) -> None:
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            runner._post_result_idle_watchdog,
            state,
            FakeStdin(),
            reader_done,
            logger,
            30.0,  # full timeout — far beyond the observation window
            proc,
            stream,
            0.1,  # limbo_grace_s — must NOT fire against a busy process
        )
        await anyio.sleep(1.0)  # ~10x the grace
        tg.cancel_scope.cancel()

    assert killed_signals == [], (
        "grace must not fire while the process is demonstrably busy"
    )
    sigterm_logs = [
        kw
        for lvl, e, kw in logger.records
        if e == "claude.post_result_idle.sigterm_after_timeout"
    ]
    assert not any(kw.get("limbo_grace_applied") is True for kw in sigterm_logs)


@pytest.mark.anyio
async def test_655_limbo_grace_still_applies_when_cpu_inactive(monkeypatch) -> None:
    """The other side of the #655 boundary: flat CPU counters (demonstrably
    idle) with no registered background work still reaps at the grace —
    #591's fast reap of genuinely quiescent husks is preserved."""
    import anyio

    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )
    from untether.utils.proc_diag import ProcessDiag

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = ClaudeRunner(claude_cmd="claude")
    runner._subcountdown_poll_interval_s = 0.02
    runner._subcountdown_limbo_detect_threshold_s = 0.05
    runner._subcountdown_sigterm_grace_s = 0.1
    runner._subcountdown_sigterm_grace_poll_s = 0.02

    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="grace-sess-655b"))
    state.result_received_at = time.monotonic() - 0.5
    stream = JsonlStreamState(expected_session=None)

    proc = _FakeProc(pid=52428, returncode=None)
    killed_signals: list[int] = []

    def _fake_killpg(pgid: int, sig: int) -> None:
        killed_signals.append(sig)
        proc.returncode = -15

    monkeypatch.setattr("os.killpg", _fake_killpg)
    # #590: signal_pid_group snapshots real /proc descendants before
    # signalling — neutralise it so tests never touch live processes.
    monkeypatch.setattr("untether.utils.subprocess.find_descendants", lambda pid: [])

    # Flat CPU counters: is_cpu_active / is_tree_cpu_active are False from
    # the second poll onward — demonstrably idle.
    def _fake_diag(pid: int) -> ProcessDiag:
        return ProcessDiag(
            pid=pid,
            alive=True,
            cpu_utime=100,
            cpu_stime=0,
            tree_cpu_utime=100,
            tree_cpu_stime=0,
        )

    monkeypatch.setattr("untether.utils.proc_diag.collect_proc_diag", _fake_diag)

    logger = _RecordingLogger()
    reader_done = anyio.Event()
    reader_done.set()

    class FakeStdin:
        async def aclose(self) -> None:
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            runner._post_result_idle_watchdog,
            state,
            FakeStdin(),
            reader_done,
            logger,
            30.0,
            proc,
            stream,
            0.1,  # limbo_grace_s — SHOULD fire against an idle process
        )
        with anyio.move_on_after(3.0):
            while signal.SIGTERM not in killed_signals:
                await anyio.sleep(0.02)
        tg.cancel_scope.cancel()

    assert signal.SIGTERM in killed_signals, (
        "grace should still reap a demonstrably idle process"
    )
    sigterm_logs = [
        kw
        for lvl, e, kw in logger.records
        if e == "claude.post_result_idle.sigterm_after_timeout"
    ]
    assert sigterm_logs and sigterm_logs[0].get("limbo_grace_applied") is True


@pytest.mark.anyio
async def test_655_limbo_grace_real_busy_subprocess_survives() -> None:
    """End-to-end #655 with a REAL subprocess and REAL /proc CPU accounting —
    no monkeypatched diag. A genuinely busy process with no registered
    background handles must survive well past the limbo grace; the eventual
    kill is the full-timeout path, not the grace."""
    import contextlib
    import os
    import subprocess as _subprocess

    import anyio

    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = ClaudeRunner(claude_cmd="claude")
    runner._subcountdown_poll_interval_s = 0.1
    runner._subcountdown_limbo_detect_threshold_s = 0.2
    runner._subcountdown_sigterm_grace_s = 0.3
    runner._subcountdown_sigterm_grace_poll_s = 0.05

    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="grace-sess-655c"))
    state.result_received_at = time.monotonic() - 0.5
    stream = JsonlStreamState(expected_session=None)

    # A real CPU-busy child in its own process group, exactly as the runner
    # spawns the CLI (start_new_session=True → pid == pgid).
    proc = _subprocess.Popen(  # noqa: ASYNC220 — fork+exec is instant; the
        # test needs Popen.poll() semantics for the ProcView adapter below.
        ["sh", "-c", "while :; do :; done"],
        start_new_session=True,
        stdout=_subprocess.DEVNULL,
        stderr=_subprocess.DEVNULL,
    )

    logger = _RecordingLogger()
    reader_done = anyio.Event()
    reader_done.set()

    class FakeStdin:
        async def aclose(self) -> None:
            pass

    class ProcView:
        """Popen adapter exposing the pid/returncode surface the watchdog
        polls (Popen.returncode only updates via poll())."""

        pid = proc.pid

        @property
        def returncode(self) -> int | None:
            return proc.poll()

    grace_s = 0.4
    timeout_s = 2.5
    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(
                runner._post_result_idle_watchdog,
                state,
                FakeStdin(),
                reader_done,
                logger,
                timeout_s,
                ProcView(),
                stream,
                grace_s,
            )
            # Well past the grace: the busy process must still be alive and
            # un-signalled — pre-#655 it was SIGTERM'd at the grace.
            await anyio.sleep(grace_s * 3)
            assert proc.poll() is None, (
                "busy subprocess must survive past the limbo grace"
            )
            assert not any(
                e == "claude.post_result_idle.sigterm_after_timeout"
                for _, e, _ in logger.records
            )
            # Let the full timeout fire and the watchdog return.
            with anyio.move_on_after(timeout_s * 3):
                while proc.poll() is None:
                    await anyio.sleep(0.05)
            tg.cancel_scope.cancel()
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)

    sigterm_logs = [
        kw
        for lvl, e, kw in logger.records
        if e == "claude.post_result_idle.sigterm_after_timeout"
    ]
    assert sigterm_logs, "full timeout should eventually reap the process"
    assert sigterm_logs[0].get("limbo_grace_applied") is False
    assert sigterm_logs[0].get("cpu_active") is True
    assert sigterm_logs[0].get("elapsed_s", 0.0) >= timeout_s * 0.8


def _limbo_level_records(logger: "_RecordingLogger") -> list[tuple[str, dict]]:
    return [(lvl, kw) for lvl, e, kw in logger.records if e == "runner.limbo_detected"]


async def _run_limbo_level_scenario(
    monkeypatch,
    *,
    session_value: str,
    pid: int,
    live_bg: bool,
    rising_cpu: bool,
) -> "_RecordingLogger":
    """Drive the subcountdown to its limbo tick and capture the log records.

    Grace is disabled (0.0) so the loop lingers long enough to observe the
    one-shot ``runner.limbo_detected`` without any kill path interfering.
    """
    import anyio

    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )
    from untether.utils.proc_diag import ProcessDiag

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = ClaudeRunner(claude_cmd="claude")
    runner._subcountdown_poll_interval_s = 0.02
    runner._subcountdown_limbo_detect_threshold_s = 0.05

    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value=session_value))
    state.result_received_at = time.monotonic() - 0.5
    if live_bg:
        state.live_wakeups["toolu_653"] = time.monotonic() + 3600.0
    stream = JsonlStreamState(expected_session=None)

    proc = _FakeProc(pid=pid, returncode=None)
    monkeypatch.setattr("os.killpg", lambda pgid, sig: None)
    monkeypatch.setattr("untether.utils.subprocess.find_descendants", lambda pid: [])

    calls = {"n": 0}

    def _fake_diag(diag_pid: int) -> ProcessDiag:
        calls["n"] += 1
        ticks = calls["n"] * 10 if rising_cpu else 100
        return ProcessDiag(
            pid=diag_pid,
            alive=True,
            cpu_utime=ticks,
            cpu_stime=0,
            tree_cpu_utime=ticks,
            tree_cpu_stime=0,
        )

    monkeypatch.setattr("untether.utils.proc_diag.collect_proc_diag", _fake_diag)

    logger = _RecordingLogger()
    reader_done = anyio.Event()
    reader_done.set()

    class FakeStdin:
        async def aclose(self) -> None:
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            runner._post_result_idle_watchdog,
            state,
            FakeStdin(),
            reader_done,
            logger,
            30.0,
            proc,
            stream,
            0.0,  # grace disabled — we only want the limbo tick
        )
        with anyio.move_on_after(3.0):
            while "runner.limbo_detected" not in logger.events():
                await anyio.sleep(0.02)
        tg.cancel_scope.cancel()

    return logger


@pytest.mark.anyio
async def test_653_limbo_detected_info_when_background_work_live(monkeypatch) -> None:
    """#653: limbo with live background work is healthy, expected behaviour
    under the liveness-aware ceiling (#646/#647) — the one-shot
    ``runner.limbo_detected`` logs at INFO, not WARNING."""
    logger = await _run_limbo_level_scenario(
        monkeypatch,
        session_value="limbo-lvl-1",
        pid=52430,
        live_bg=True,
        rising_cpu=False,
    )
    records = _limbo_level_records(logger)
    assert records, "limbo_detected should have fired"
    assert all(lvl == "info" for lvl, _ in records)
    assert records[0][1].get("live_background_work") is True


@pytest.mark.anyio
async def test_653_limbo_detected_info_when_cpu_active(monkeypatch) -> None:
    """#653/#655: limbo with no registered handles but a demonstrably busy
    process (rising CPU) is also healthy — INFO, not WARNING."""
    logger = await _run_limbo_level_scenario(
        monkeypatch,
        session_value="limbo-lvl-2",
        pid=52431,
        live_bg=False,
        rising_cpu=True,
    )
    records = _limbo_level_records(logger)
    assert records, "limbo_detected should have fired"
    assert all(lvl == "info" for lvl, _ in records)
    assert records[0][1].get("live_background_work") is False


@pytest.mark.anyio
async def test_653_limbo_detected_warning_when_quiescent(monkeypatch) -> None:
    """#653: limbo with no background work and a flat CPU counter is the
    genuinely-stuck case the warning was written for — stays WARNING."""
    logger = await _run_limbo_level_scenario(
        monkeypatch,
        session_value="limbo-lvl-3",
        pid=52432,
        live_bg=False,
        rising_cpu=False,
    )
    records = _limbo_level_records(logger)
    assert records, "limbo_detected should have fired"
    assert all(lvl == "warning" for lvl, _ in records)


@pytest.mark.anyio
async def test_591_limbo_grace_zero_disables_shortcut(monkeypatch) -> None:
    """limbo_grace_s=0 disables the shortcut — the full timeout applies."""
    import anyio

    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = ClaudeRunner(claude_cmd="claude")
    runner._subcountdown_poll_interval_s = 0.02

    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="grace-sess-3"))
    state.result_received_at = time.monotonic() - 0.5
    stream = JsonlStreamState(expected_session=None)

    proc = _FakeProc(pid=52426, returncode=None)
    killed_signals: list[int] = []
    monkeypatch.setattr("os.killpg", lambda pgid, sig: killed_signals.append(sig))
    # #590: signal_pid_group snapshots real /proc descendants before
    # signalling — neutralise it so tests never touch live processes.
    monkeypatch.setattr("untether.utils.subprocess.find_descendants", lambda pid: [])

    logger = _RecordingLogger()
    reader_done = anyio.Event()
    reader_done.set()

    class FakeStdin:
        async def aclose(self) -> None:
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            runner._post_result_idle_watchdog,
            state,
            FakeStdin(),
            reader_done,
            logger,
            30.0,
            proc,
            stream,
            0.0,  # disabled
        )
        await anyio.sleep(0.5)
        tg.cancel_scope.cancel()

    assert killed_signals == [], "grace=0 must fall back to the full timeout"


@pytest.mark.anyio
async def test_590_limbo_refreshes_orphan_snapshot(monkeypatch) -> None:
    """#590: limbo detection extends state.orphan_pid_snapshot from the live
    RECURSIVE descendant walk (find_descendants) so late-spawned MCP leakers —
    including npx→node grandchildren, which diag.child_pids (direct children
    only) missed — are visible to the post-exit sweep."""

    import anyio

    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = ClaudeRunner(claude_cmd="claude")
    runner._subcountdown_poll_interval_s = 0.02
    runner._subcountdown_limbo_detect_threshold_s = 0.05

    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="orphan-sess-1"))
    state.result_received_at = time.monotonic() - 0.5
    state.orphan_pid_snapshot.append(900)  # pre-existing reader-done capture
    stream = JsonlStreamState(expected_session=None)

    proc = _FakeProc(pid=62424, returncode=None)
    # collect_proc_diag drives only the diagnostic log line now; the snapshot
    # comes from the recursive find_descendants walk. A real ProcessDiag is
    # required since the #650 subcountdown tick feeds it to is_cpu_active.
    from untether.utils.proc_diag import ProcessDiag

    monkeypatch.setattr(
        "untether.utils.proc_diag.collect_proc_diag",
        lambda pid: ProcessDiag(
            pid=pid, alive=True, child_pids=[901], rss_kb=1000, tcp_total=3
        ),
    )
    monkeypatch.setattr(
        "untether.utils.proc_diag.find_descendants",
        lambda pid: [901, 902, 900],  # 902 is the grandchild direct-children missed
    )

    logger = _RecordingLogger()
    reader_done = anyio.Event()
    reader_done.set()

    class FakeStdin:
        async def aclose(self) -> None:
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            runner._post_result_idle_watchdog,
            state,
            FakeStdin(),
            reader_done,
            logger,
            30.0,
            proc,
            stream,
            0.0,  # grace disabled — we only want the limbo tick
        )
        with anyio.move_on_after(3.0):
            while "runner.limbo_detected" not in logger.events():
                await anyio.sleep(0.02)
        tg.cancel_scope.cancel()

    assert "runner.limbo_detected" in logger.events()
    # 901/902 added; 900 not duplicated.
    assert state.orphan_pid_snapshot == [900, 901, 902]


# ===========================================================================
# #592 — pre-first-result silence cap (the 8-day-zombie dead zone)
# ===========================================================================


def _silence_watchdog_runner() -> "ClaudeRunner":
    from untether.runners.claude import ClaudeRunner

    runner = ClaudeRunner(claude_cmd="claude")
    runner._watchdog_min_poll_s = 0.02
    runner._subcountdown_sigterm_grace_s = 0.1
    runner._subcountdown_sigterm_grace_poll_s = 0.02
    return runner


@pytest.mark.anyio
async def test_592_pre_result_silence_cap_kills_silent_run(monkeypatch) -> None:
    """A run with zero stream output and no result is killed once the
    silence cap elapses; the reason lands in stderr_capture so the run's
    error message explains itself."""
    import anyio

    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
    )

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = _silence_watchdog_runner()
    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="silent-sess-1"))
    # result_received_at stays None — pre-result forever.
    stream = JsonlStreamState(expected_session=None)

    proc = _FakeProc(pid=72424, returncode=None)
    killed_signals: list[int] = []

    def _fake_killpg(pgid: int, sig: int) -> None:
        killed_signals.append(sig)
        proc.returncode = -15  # SIGTERM obeyed

    monkeypatch.setattr("os.killpg", _fake_killpg)
    monkeypatch.setattr("untether.utils.subprocess.find_descendants", lambda pid: [])

    logger = _RecordingLogger()
    reader_done = anyio.Event()  # never set — the reader is blocked forever

    class FakeStdin:
        async def aclose(self) -> None:
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            runner._post_result_idle_watchdog,
            state,
            FakeStdin(),
            reader_done,
            logger,
            0.2,  # post-result timeout (drives poll cadence only here)
            proc,
            stream,
            0.0,  # limbo grace off
            0.15,  # pre_result_silence_timeout_s — the cap under test
        )
        # Wait for the watchdog's own exit log, not just the SIGTERM: it
        # logs task_exited only after its grace poll, so cancelling on the
        # signal alone raced it under load.
        with anyio.move_on_after(3.0):
            while not any(
                e == "claude.post_result_idle.task_exited"
                for _lvl, e, _kw in logger.records
            ):
                await anyio.sleep(0.02)
        tg.cancel_scope.cancel()

    assert signal.SIGTERM in killed_signals
    assert "claude.pre_result_silence.cancel" in logger.events("warning")
    exit_reasons = [
        kw.get("reason")
        for lvl, e, kw in logger.records
        if e == "claude.post_result_idle.task_exited"
    ]
    assert "pre_result_silence_cancelled" in exit_reasons
    assert any("pre-result silence cap" in line for line in stream.stderr_capture)
    assert state.pre_result_silence_killed is True


@pytest.mark.anyio
async def test_592_silence_cap_suppressed_by_pending_request(monkeypatch) -> None:
    """A pending permission request (e.g. plan-mode approval wait) must
    suppress the cap — cron+plan-mode long idles are by design."""
    import anyio

    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
    )

    sid = "silent-sess-2"
    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()
    _REQUEST_TO_SESSION["req_silence"] = sid
    try:
        runner = _silence_watchdog_runner()
        state = ClaudeStreamState()
        state.factory.started(ResumeToken(engine="claude", value=sid))
        stream = JsonlStreamState(expected_session=None)

        proc = _FakeProc(pid=72425, returncode=None)
        killed_signals: list[int] = []
        monkeypatch.setattr("os.killpg", lambda pgid, sig: killed_signals.append(sig))

        logger = _RecordingLogger()
        reader_done = anyio.Event()

        class FakeStdin:
            async def aclose(self) -> None:
                pass

        async with anyio.create_task_group() as tg:
            tg.start_soon(
                runner._post_result_idle_watchdog,
                state,
                FakeStdin(),
                reader_done,
                logger,
                0.2,
                proc,
                stream,
                0.0,
                0.1,
            )
            await anyio.sleep(0.6)
            tg.cancel_scope.cancel()

        assert killed_signals == []
        assert "claude.pre_result_silence.suppressed" in logger.events("info")
        assert state.pre_result_silence_killed is False
    finally:
        _REQUEST_TO_SESSION.clear()


@pytest.mark.anyio
async def test_592_silence_cap_suppressed_by_live_background_work(
    monkeypatch,
) -> None:
    """Live background work (pending wakeup) suppresses the cap."""
    import anyio

    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
    )

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = _silence_watchdog_runner()
    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="silent-sess-3"))
    state.live_wakeups["toolu_silent"] = time.monotonic() + 3600.0
    stream = JsonlStreamState(expected_session=None)

    proc = _FakeProc(pid=72426, returncode=None)
    killed_signals: list[int] = []
    monkeypatch.setattr("os.killpg", lambda pgid, sig: killed_signals.append(sig))

    logger = _RecordingLogger()
    reader_done = anyio.Event()

    class FakeStdin:
        async def aclose(self) -> None:
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            runner._post_result_idle_watchdog,
            state,
            FakeStdin(),
            reader_done,
            logger,
            0.2,
            proc,
            stream,
            0.0,
            0.1,
        )
        await anyio.sleep(0.6)
        tg.cancel_scope.cancel()

    assert killed_signals == []
    assert state.pre_result_silence_killed is False


@pytest.mark.anyio
async def test_592_silence_cap_zero_disables(monkeypatch) -> None:
    """pre_result_silence_timeout=0 disables the cap entirely."""
    import anyio

    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
    )

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = _silence_watchdog_runner()
    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="silent-sess-4"))
    stream = JsonlStreamState(expected_session=None)

    proc = _FakeProc(pid=72427, returncode=None)
    killed_signals: list[int] = []
    monkeypatch.setattr("os.killpg", lambda pgid, sig: killed_signals.append(sig))

    logger = _RecordingLogger()
    reader_done = anyio.Event()

    class FakeStdin:
        async def aclose(self) -> None:
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            runner._post_result_idle_watchdog,
            state,
            FakeStdin(),
            reader_done,
            logger,
            0.2,
            proc,
            stream,
            0.0,
            0.0,  # disabled
        )
        await anyio.sleep(0.5)
        tg.cancel_scope.cancel()

    assert killed_signals == []
    assert state.pre_result_silence_killed is False


# --- #590: orphan descendant snapshot capture -------------------------------


def test_capture_orphan_descendants_populates_snapshot_on_result(monkeypatch) -> None:
    """#590 regression: processing a result event captures the live descendant
    PIDs into orphan_pid_snapshot — the ONLY snapshot that fires on a fast
    clean rc=0 run (no limbo, leader may exit before reader-done). This closes
    the gap that leaked one dembrandt-mcp child (a pgroup escapee) per run.
    """
    monkeypatch.setattr(
        "untether.utils.proc_diag.find_descendants", lambda pid: [111, 222, 333]
    )
    state = ClaudeStreamState()
    state.pid = 40000  # leader alive at result time
    event = claude_schema.StreamResultMessage(
        subtype="success",
        duration_ms=100,
        duration_api_ms=50,
        is_error=False,
        num_turns=1,
        session_id="sess-590",
        result="done",
    )
    translate_claude_event(event, title="claude", state=state, factory=state.factory)
    assert state.orphan_pid_snapshot == [111, 222, 333]


def test_capture_orphan_descendants_dedups(monkeypatch) -> None:
    """The helper appends only PIDs not already recorded, so the result /
    limbo / reader-done refresh points never double-record."""
    monkeypatch.setattr(
        "untether.utils.proc_diag.find_descendants", lambda pid: [111, 222]
    )
    state = ClaudeStreamState()
    state.pid = 40001
    state.orphan_pid_snapshot = [111]
    claude_runner._capture_orphan_descendants(state, source="result")
    assert state.orphan_pid_snapshot == [111, 222]


def test_capture_orphan_descendants_noop_without_pid(monkeypatch) -> None:
    """No PID (pre-spawn / non-Linux) → no walk, no capture, no crash."""
    called = False

    def _fd(pid):
        nonlocal called
        called = True
        return [999]

    monkeypatch.setattr("untether.utils.proc_diag.find_descendants", _fd)
    state = ClaudeStreamState()
    state.pid = None
    claude_runner._capture_orphan_descendants(state, source="result")
    assert state.orphan_pid_snapshot == []
    assert called is False


def test_capture_orphan_descendants_swallows_oserror(monkeypatch) -> None:
    """/proc read errors are best-effort — swallowed, snapshot unchanged."""

    def _raise(pid):
        raise OSError("proc gone")

    monkeypatch.setattr("untether.utils.proc_diag.find_descendants", _raise)
    state = ClaudeStreamState()
    state.pid = 40002
    claude_runner._capture_orphan_descendants(state, source="result")
    assert state.orphan_pid_snapshot == []


# ---------------------------------------------------------------------------
# #647/#646 — liveness-aware post-result ceiling
# ---------------------------------------------------------------------------


def _bg_diag(pid: int):
    """ProcessDiag stand-in: alive, has children, CPU data indeterminate —
    the deterministic 'not demonstrably idle' shape for ceiling tests."""
    from untether.utils.proc_diag import ProcessDiag

    return ProcessDiag(pid=pid, alive=True, child_pids=[1234], rss_kb=1000)


@pytest.mark.anyio
async def test_647_subcountdown_extends_ceiling_while_bg_work_live(
    monkeypatch,
) -> None:
    """Live background subagents defer the post-result SIGTERM past the fixed
    deadline; the kill fires only once the background work is gone."""
    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = ClaudeRunner(claude_cmd="claude")
    runner._subcountdown_poll_interval_s = 0.02
    runner._subcountdown_limbo_detect_threshold_s = 0.05
    runner._subcountdown_sigterm_grace_s = 0.1
    runner._subcountdown_sigterm_grace_poll_s = 0.02

    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="bg-hold-sess-1"))
    state.result_received_at = time.monotonic() - 0.5
    # A live default-background Agent handle (#646 workload class).
    state.live_bg_agents.add("toolu_bg_agent")
    state.bg_agent_deadlines["toolu_bg_agent"] = time.monotonic() + 3600.0
    stream = JsonlStreamState(expected_session=None)

    proc = _FakeProc(pid=54241, returncode=None)
    killed_signals: list[int] = []

    def _fake_killpg(pgid: int, sig: int) -> None:
        killed_signals.append(sig)
        proc.returncode = -15

    monkeypatch.setattr("os.killpg", _fake_killpg)
    monkeypatch.setattr("untether.utils.subprocess.find_descendants", lambda pid: [])
    monkeypatch.setattr("untether.utils.proc_diag.collect_proc_diag", _bg_diag)

    logger = _RecordingLogger()
    reader_done = anyio.Event()
    reader_done.set()

    class FakeStdin:
        async def aclose(self) -> None:
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            runner._post_result_idle_watchdog,
            state,
            FakeStdin(),
            reader_done,
            logger,
            0.1,  # timeout_s — the fixed deadline expires almost immediately
            proc,
            stream,
            0.0,  # limbo_grace_s disabled — full deadline applies
            3600.0,
            30.0,  # bg_max_hold_s — generous, far beyond the test's patience
        )
        # Let several deadline evaluations pass with live background work.
        await anyio.sleep(0.4)
        assert killed_signals == [], (
            "SIGTERM must be deferred while background work is live"
        )
        assert any(
            e == "claude.post_result_idle.ceiling_extended"
            for _, e, _ in logger.records
        )
        # Background work finishes — the next deadline check must fire.
        state.live_bg_agents.clear()
        state.bg_agent_deadlines.clear()
        with anyio.move_on_after(3.0):
            while signal.SIGTERM not in killed_signals:
                await anyio.sleep(0.02)
        tg.cancel_scope.cancel()

    assert signal.SIGTERM in killed_signals, (
        "SIGTERM should fire once background work is gone"
    )


@pytest.mark.anyio
async def test_647_subcountdown_bg_hold_cap_bounds_extension(monkeypatch) -> None:
    """The liveness-aware extension is bounded: past ``bg_max_hold_s`` the
    SIGTERM fires even with live background work, and the log carries the
    ``live_background_work=True`` marker #647 monitoring keys on."""
    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = ClaudeRunner(claude_cmd="claude")
    runner._subcountdown_poll_interval_s = 0.02
    runner._subcountdown_limbo_detect_threshold_s = 0.05
    runner._subcountdown_sigterm_grace_s = 0.1
    runner._subcountdown_sigterm_grace_poll_s = 0.02

    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="bg-hold-sess-2"))
    state.result_received_at = time.monotonic() - 0.5
    state.live_bg_agents.add("toolu_bg_agent")
    state.bg_agent_deadlines["toolu_bg_agent"] = time.monotonic() + 3600.0
    stream = JsonlStreamState(expected_session=None)

    proc = _FakeProc(pid=54242, returncode=None)
    killed_signals: list[int] = []

    def _fake_killpg(pgid: int, sig: int) -> None:
        killed_signals.append(sig)
        proc.returncode = -15

    monkeypatch.setattr("os.killpg", _fake_killpg)
    monkeypatch.setattr("untether.utils.subprocess.find_descendants", lambda pid: [])
    monkeypatch.setattr("untether.utils.proc_diag.collect_proc_diag", _bg_diag)

    logger = _RecordingLogger()
    reader_done = anyio.Event()
    reader_done.set()

    class FakeStdin:
        async def aclose(self) -> None:
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            runner._post_result_idle_watchdog,
            state,
            FakeStdin(),
            reader_done,
            logger,
            0.05,  # timeout_s
            proc,
            stream,
            0.0,  # limbo_grace_s disabled
            3600.0,
            0.08,  # bg_max_hold_s — cap expires almost immediately
        )
        with anyio.move_on_after(3.0):
            while signal.SIGTERM not in killed_signals:
                await anyio.sleep(0.02)
        tg.cancel_scope.cancel()

    assert signal.SIGTERM in killed_signals, "cap must bound the extension"
    sigterm_logs = [
        kw
        for _, e, kw in logger.records
        if e == "claude.post_result_idle.sigterm_after_timeout"
    ]
    assert sigterm_logs and sigterm_logs[0].get("live_background_work") is True


@pytest.mark.anyio
async def test_650_subcountdown_ticks_are_logged(monkeypatch) -> None:
    """#650 defect (3): the subcountdown loop must emit periodic
    ``subcountdown_tick`` lines — previously it logged nothing between the
    one-shot limbo warning and its exit, and the bridge's stall detector won
    the race inside that blackout."""
    from untether.runner import JsonlStreamState
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = ClaudeRunner(claude_cmd="claude")
    runner._subcountdown_poll_interval_s = 0.02
    runner._subcountdown_limbo_detect_threshold_s = 0.05
    runner._subcountdown_tick_log_interval_s = 0.01

    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="tick-sess-1"))
    state.result_received_at = time.monotonic() - 0.5
    stream = JsonlStreamState(expected_session=None)

    proc = _FakeProc(pid=54243, returncode=None)
    monkeypatch.setattr("untether.utils.proc_diag.collect_proc_diag", _bg_diag)

    logger = _RecordingLogger()
    reader_done = anyio.Event()
    reader_done.set()

    class FakeStdin:
        async def aclose(self) -> None:
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            runner._post_result_idle_watchdog,
            state,
            FakeStdin(),
            reader_done,
            logger,
            30.0,  # far beyond the test window — the loop just idles
            proc,
            stream,
            0.0,  # limbo_grace_s disabled so nothing fires
            3600.0,
        )
        await anyio.sleep(0.3)
        tg.cancel_scope.cancel()

    ticks = [
        kw
        for _, e, kw in logger.records
        if e == "claude.post_result_idle.subcountdown_tick"
    ]
    assert len(ticks) >= 2, "expected periodic subcountdown ticks"
    # Once past the limbo threshold the ticks must keep coming and say so.
    assert any(kw.get("in_limbo") is True for kw in ticks)


def test_647_session_live_bg_count_reads_registry() -> None:
    """The bridge-facing helper reports live background handles for a
    registered session and 0 for unknown/idle sessions."""
    from untether.runners.claude import (
        _SESSION_BG_STATE,
        session_live_bg_count,
    )

    state = ClaudeStreamState()
    state.live_bg_agents.add("toolu_1")
    state.bg_agent_deadlines["toolu_1"] = time.monotonic() + 3600.0
    _SESSION_BG_STATE["bg-count-sess"] = state
    try:
        assert session_live_bg_count("bg-count-sess") == 1
        assert session_live_bg_count("missing-sess") == 0
        # Aged-out handle no longer counts.
        state.bg_agent_deadlines["toolu_1"] = time.monotonic() - 1.0
        assert session_live_bg_count("bg-count-sess") == 0
    finally:
        _SESSION_BG_STATE.pop("bg-count-sess", None)


def test_654_session_linger_info_reads_registries() -> None:
    """#654: `session_linger_info` reports (post_result, bg_count) for a
    live session owner so the queued-progress path can explain the wait."""
    from untether.runners.claude import (
        _SESSION_BG_STATE,
        _SESSION_STDIN,
        session_linger_info,
    )

    sid = "linger-sess-1"
    state = ClaudeStreamState()
    try:
        # No live owner at all.
        assert session_linger_info(sid) is None

        # Live owner, result not yet delivered — normal mid-run queue.
        _SESSION_STDIN[sid] = object()
        _SESSION_BG_STATE[sid] = state
        assert session_linger_info(sid) == (False, 0)

        # Post-result with a live background handle.
        state.result_received_at = time.monotonic() - 1.0
        state.live_bg_agents.add("toolu_654")
        state.bg_agent_deadlines["toolu_654"] = time.monotonic() + 3600.0
        assert session_linger_info(sid) == (True, 1)

        # Post-result, handles aged out (the #655 shape) — still reported
        # as post-result so the note can explain the wait generically.
        state.bg_agent_deadlines["toolu_654"] = time.monotonic() - 1.0
        assert session_linger_info(sid) == (True, 0)
    finally:
        _SESSION_STDIN.pop(sid, None)
        _SESSION_BG_STATE.pop(sid, None)


# ---------------------------------------------------------------------------
# #692: subscription-cap reset harvested from result-error text
# ---------------------------------------------------------------------------


# #790: a confirmed rejection that carries no resetsAt of its own — the shape
# the #692/#701 fallback tiers still serve.
_REJECTED_NO_RESET = {
    "type": "rate_limit_event",
    "rate_limit_info": {"status": "rejected", "rateLimitType": "five_hour"},
}


@pytest.fixture
def clean_reset_latch(monkeypatch):
    """Isolate the module-level reset latch and pin the latch key."""
    from untether.runners import claude as claude_mod

    monkeypatch.setattr(claude_mod, "_RATE_LIMIT_RESET_LATCH", {})
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return claude_mod._RATE_LIMIT_RESET_LATCH


def _reset_text_at(dt) -> str:
    """Build the upstream error string for a UTC wall-clock datetime."""
    hour12 = dt.hour % 12 or 12
    ampm = "am" if dt.hour < 12 else "pm"
    return (
        f"You've hit your session limit · resets {hour12}:{dt.minute:02d}{ampm} (UTC)"
    )


def test_parse_reset_clause_future_time() -> None:
    from datetime import UTC, datetime, timedelta

    from untether.runners.claude import _parse_rate_limit_reset_clause

    target = datetime.now(UTC) + timedelta(hours=2)
    parsed = _parse_rate_limit_reset_clause(_reset_text_at(target))
    assert parsed is not None
    wait_s, display = parsed
    # Within a minute of 2h (seconds are floored off the clause).
    assert 2 * 3600 - 90 < wait_s <= 2 * 3600 + 5
    assert "(UTC)" in display


def test_parse_reset_clause_rolls_to_next_day() -> None:
    from datetime import UTC, datetime, timedelta

    from untether.runners.claude import _parse_rate_limit_reset_clause

    target = datetime.now(UTC) - timedelta(minutes=10)
    parsed = _parse_rate_limit_reset_clause(_reset_text_at(target))
    assert parsed is not None
    wait_s, _ = parsed
    # ~23h50m away after the next-day roll.
    assert 23 * 3600 < wait_s <= 24 * 3600


def test_parse_reset_clause_just_expired_returns_none() -> None:
    from datetime import UTC, datetime

    from untether.runners.claude import _parse_rate_limit_reset_clause

    # "resets 5:30pm" parsed at 5:30:NN pm — same minute, just expired;
    # must NOT roll ~24h forward.
    now = datetime.now(UTC)
    assert _parse_rate_limit_reset_clause(_reset_text_at(now)) is None


def test_parse_reset_clause_fail_closed_variants() -> None:
    from untether.runners.claude import _parse_rate_limit_reset_clause

    # No timezone → unresolvable clock → no latch.
    assert _parse_rate_limit_reset_clause("resets 5:30pm") is None
    # Unknown timezone.
    assert _parse_rate_limit_reset_clause("resets 5:30pm (Mars/Olympus)") is None
    # Invalid hour.
    assert _parse_rate_limit_reset_clause("resets 13:30pm (UTC)") is None
    # No clause at all / empty / None.
    assert _parse_rate_limit_reset_clause("You've hit your session limit") is None
    assert _parse_rate_limit_reset_clause("") is None
    assert _parse_rate_limit_reset_clause(None) is None


def test_parse_reset_clause_uppercase_and_no_minutes() -> None:
    from datetime import UTC, datetime, timedelta

    from untether.runners.claude import _parse_rate_limit_reset_clause

    target = (datetime.now(UTC) + timedelta(hours=3)).replace(minute=0)
    hour12 = target.hour % 12 or 12
    ampm = "AM" if target.hour < 12 else "PM"
    parsed = _parse_rate_limit_reset_clause(f"Limit hit · resets {hour12}{ampm} (UTC)")
    assert parsed is not None
    wait_s, _ = parsed
    assert 0 < wait_s <= 4 * 3600


def test_format_wait_approx_rounds_up() -> None:
    from untether.runners.claude import _format_wait_approx

    assert _format_wait_approx(30) == "~1 min"
    assert _format_wait_approx(90) == "~2 min"
    assert _format_wait_approx(33 * 60) == "~33 min"
    assert _format_wait_approx(2 * 3600) == "~2h"
    assert _format_wait_approx(2 * 3600 + 5 * 60) == "~2h 5m"


def test_result_error_latches_reset_and_rejected_events_without_reset_use_it(
    clean_reset_latch,
) -> None:
    """#692 end-to-end: an is_error result carrying the reset clause latches
    the deadline; a subsequent rejected rate_limit_event that carries no
    resetsAt of its own renders the honest wait instead of the ~60s guess,
    and repeated events sharing the latch accumulate only the extension,
    not the full window each time. (#790 re-scoped this from "bare" events:
    those no longer imply a throttle.)"""
    import time as _time
    from datetime import UTC, datetime, timedelta

    state = ClaudeStreamState()
    target = datetime.now(UTC) + timedelta(minutes=33)
    result_event = {
        "type": "result",
        "subtype": "error_during_execution",
        "is_error": True,
        "num_turns": 10,
        "duration_ms": 450000,
        "duration_api_ms": 420000,
        "session_id": "cap-session-1",
        "result": _reset_text_at(target),
    }
    translate_claude_event(
        _decode_event(result_event),
        title="claude",
        state=state,
        factory=state.factory,
    )
    # Latched on the state for post-result stall context…
    assert state.awaiting_rate_limit_retry() is True
    assert state.rate_limit_wait_until - _time.monotonic() > 25 * 60
    # …and process-wide for the NEXT run's rejected events.
    assert clean_reset_latch

    state2 = ClaudeStreamState()
    events = translate_claude_event(
        _decode_event(_REJECTED_NO_RESET),
        title="claude",
        state=state2,
        factory=state2.factory,
    )
    title = events[0].action.title
    assert "Rate limited until" in title
    assert "(UTC)" in title
    assert "min)" in title
    # NOT the bare-default copy.
    assert "waiting to retry (~60s)" not in title
    first_total = state2.rate_limit_total_s
    assert first_total > 25 * 60

    # A second rejected event against the same latch must not double-count.
    translate_claude_event(
        _decode_event(_REJECTED_NO_RESET),
        title="claude",
        state=state2,
        factory=state2.factory,
    )
    assert state2.rate_limit_count == 2
    assert state2.rate_limit_total_s - first_total < 5.0


def test_rejected_without_latch_keeps_default(clean_reset_latch) -> None:
    """#657 → #790: a confirmed rejection with no timing and no latch keeps
    the conservative 60s default (bare events no longer latch at all)."""
    from untether.runners.claude import DEFAULT_REJECTED_RATE_LIMIT_WAIT_S

    state = ClaudeStreamState()
    events = translate_claude_event(
        _decode_event(_REJECTED_NO_RESET),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert "waiting to retry" in events[0].action.title
    assert state.rate_limit_total_s == DEFAULT_REJECTED_RATE_LIMIT_WAIT_S


def test_expired_latch_pruned(clean_reset_latch) -> None:
    import time as _time

    from untether.runners import claude as claude_mod

    clean_reset_latch["default"] = (_time.monotonic() - 5.0, "5:30pm (UTC)")
    assert claude_mod._latched_rate_limit_reset() is None
    assert clean_reset_latch == {}


def test_ok_result_does_not_latch(clean_reset_latch) -> None:
    """A successful result mentioning 'resets' text must not arm the latch
    (only error results are harvested)."""
    state = ClaudeStreamState()
    result_event = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 2,
        "duration_ms": 5000,
        "duration_api_ms": 4000,
        "session_id": "ok-session",
        "result": "Done. FYI quota resets 5:30pm (Australia/Melbourne).",
    }
    translate_claude_event(
        _decode_event(result_event),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert clean_reset_latch == {}


# ---------------------------------------------------------------------------
# #701 — action-based caps carry no reset time; show the remedy, not a timer
# ---------------------------------------------------------------------------


_ACTION_CAP_TEXT = (
    "You've reached your Fable 5 limit. Run /usage-credits to continue "
    "or switch models with /model."
)


@pytest.fixture
def clean_action_latch(monkeypatch):
    """Isolate the module-level action-required latch and pin the latch key."""
    from untether.runners import claude as claude_mod

    monkeypatch.setattr(claude_mod, "_RATE_LIMIT_ACTION_LATCH", {})
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    return claude_mod._RATE_LIMIT_ACTION_LATCH


def test_parse_action_required_cap_shapes() -> None:
    from untether.runners.claude import _parse_action_required_cap

    # The nsd 2026-07-27 verbatim string.
    assert _parse_action_required_cap(_ACTION_CAP_TEXT) == "Fable 5"
    # Remedy present via the /model spelling only.
    assert (
        _parse_action_required_cap(
            "You've reached your Opus 5 limit. Switch models with /model."
        )
        == "Opus 5"
    )


def test_parse_action_required_cap_fail_closed() -> None:
    """A time-based cap must NOT be claimed as action-required — #692 owns it."""
    from untether.runners.claude import _parse_action_required_cap

    assert (
        _parse_action_required_cap(
            "You've hit your session limit · resets 7:50pm (Australia/Melbourne)"
        )
        is None
    )
    # "reached your … limit" phrasing without the remedy is not this class.
    assert _parse_action_required_cap("You've reached your session limit.") is None
    # #922: both halves are required — a remedy with no cap clause is not
    # this class (it used to latch with "").
    assert _parse_action_required_cap("Limit reached. Run /usage-credits.") is None
    assert _parse_action_required_cap("") is None
    assert _parse_action_required_cap(None) is None


def test_action_cap_result_latches_and_rejected_events_show_remedy(
    clean_action_latch, clean_reset_latch
) -> None:
    """#701 end-to-end: the no-time cap latches, and the next rejected
    rate_limit_event without a resetsAt names the remedy instead of
    implying a ~60s wait."""
    from untether.runners.claude import DEFAULT_REJECTED_RATE_LIMIT_WAIT_S

    state = ClaudeStreamState()
    translate_claude_event(
        _decode_event(
            {
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": True,
                "num_turns": 20,
                "duration_ms": 450000,
                "duration_api_ms": 420000,
                "session_id": "action-cap-1",
                "result": _ACTION_CAP_TEXT,
            }
        ),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert clean_action_latch
    # No reset clause in this text → #692's latch stays empty.
    assert clean_reset_latch == {}

    state2 = ClaudeStreamState()
    events = translate_claude_event(
        _decode_event(_REJECTED_NO_RESET),
        title="claude",
        state=state2,
        factory=state2.factory,
    )
    title = events[0].action.title
    assert "Fable 5 limit reached" in title
    assert "/usage-credits" not in title
    assert "/model" in title
    # The whole point: no countdown copy.
    assert "waiting to retry" not in title
    assert "retrying in" not in title
    # …but the stall detector still gets a deadline so a throttled session is
    # not mistaken for a hung one.
    assert state2.rate_limit_wait_until > 0
    assert state2.rate_limit_total_s == DEFAULT_REJECTED_RATE_LIMIT_WAIT_S


def test_reset_latch_beats_action_latch(clean_action_latch, clean_reset_latch) -> None:
    """Tier order: a harvested reset time (#692) outranks the action remedy —
    a real deadline is more actionable than a generic remedy hint."""
    import time as _time

    clean_reset_latch["default"] = (_time.monotonic() + 1800.0, "7:50pm (UTC)")
    clean_action_latch["default"] = (_time.monotonic() + 1800.0, "Fable 5", "model")

    state = ClaudeStreamState()
    events = translate_claude_event(
        _decode_event(_REJECTED_NO_RESET),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert "Rate limited until 7:50pm (UTC)" in events[0].action.title


def test_expired_action_latch_pruned(clean_action_latch) -> None:
    import time as _time

    from untether.runners import claude as claude_mod

    clean_action_latch["default"] = (_time.monotonic() - 5.0, "Fable 5", "model")
    assert claude_mod._latched_action_required() is None
    assert clean_action_latch == {}


def test_action_latch_falls_back_to_default_when_absent(clean_action_latch) -> None:
    """#657 → #790: an unlatched rejection with no timing keeps the 60s
    default."""
    state = ClaudeStreamState()
    events = translate_claude_event(
        _decode_event(_REJECTED_NO_RESET),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert "waiting to retry" in events[0].action.title


def test_bare_event_ignores_armed_latches(
    clean_action_latch, clean_reset_latch
) -> None:
    """#790: a bare event is not a throttle signal even while the #692/#701
    latches are armed — the latches only enrich a *confirmed* rejection."""
    import time as _time

    clean_reset_latch["default"] = (_time.monotonic() + 1800.0, "7:50pm (UTC)")
    clean_action_latch["default"] = (_time.monotonic() + 1800.0, "Fable 5", "model")
    state = ClaudeStreamState()
    events = translate_claude_event(
        _decode_event({"type": "rate_limit_event"}),
        title="claude",
        state=state,
        factory=state.factory,
    )
    assert events == []
    assert state.awaiting_rate_limit_retry() is False


def test_action_title_without_model_name() -> None:
    from untether.runners.claude import _format_action_required_title

    assert _format_action_required_title("").startswith("⛔ Model limit reached")
    assert "/usage-credits" not in _format_action_required_title("")
    assert _format_action_required_title("").endswith(
        "switch with /model or manage usage credits on claude.ai"
    )


# ---------------------------------------------------------------------------
# #922 — the action-required latch on the CLI's current headless wording
# ---------------------------------------------------------------------------

_922_CHANNELO_TEXT = (
    "You've reached your Fable limit. Switch to another model, or manage usage "
    "credits at claude.ai/settings/usage?from=cc_cli_limit_message, to continue."
)

# The `${K}` remedy suffix of CLI 2.1.289's headless builder: empty when the
# account can't buy credits, else the personal or the Team/Enterprise URL.
_922_K_VARIANTS = (
    "",
    ", or manage usage credits at claude.ai/settings/usage?from=cc_cli_limit_message,",
    ", or manage usage credits at claude.ai/admin-settings/usage,",
)

# (cap sentence, expected model, expected kind, expected title prefix)
_922_HEADLESS_CAPS = (
    ("You've reached your Fable limit.", "Fable", "model", "⛔ Fable limit reached"),
    (
        "Opus 5.5 requires usage credits.",
        "Opus 5.5",
        "model_credits",
        "⛔ Opus 5.5 needs usage credits",
    ),
    ("You're out of usage credits.", "", "credits", "⛔ Usage credits used up"),
    (
        "You've hit your monthly spend limit.",
        "",
        "spend",
        "⛔ Monthly spend limit reached",
    ),
    (
        "You've hit your channel's monthly spend limit.",
        "",
        "spend",
        "⛔ Monthly spend limit reached",
    ),
    (
        "You've hit your team's shared budget.",
        "",
        "team_budget",
        "⛔ Team budget reached",
    ),
    # #1238: CLI 2.1.326 renamed the team budget and added its reset.
    (
        "You've hit your team's pooled group budget.",
        "",
        "team_budget",
        "⛔ Team budget reached",
    ),
    (
        "You've hit your team's pooled group budget. It resets Dec 1, 9am (UTC).",
        "",
        "team_budget",
        "⛔ Team budget reached",
    ),
    (
        "You've hit your individual spend limit.",
        "",
        "spend",
        "⛔ Monthly spend limit reached",
    ),
    (
        "You've hit your org's monthly spend limit.",
        "",
        "spend",
        "⛔ Monthly spend limit reached",
    ),
    (
        "You've hit your individual usage limit.",
        "",
        "usage_limit",
        "⛔ Usage limit reached",
    ),
    (
        "You've hit your org's monthly usage limit.",
        "",
        "usage_limit",
        "⛔ Usage limit reached",
    ),
    (
        "You've hit your channel's monthly usage limit.",
        "",
        "usage_limit",
        "⛔ Usage limit reached",
    ),
    (
        "Your org is out of usage · add funds to continue.",
        "",
        "credits",
        "⛔ Usage credits used up",
    ),
)


def _922_result(text: str | None, **extra) -> dict:
    payload: dict = {
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "num_turns": 1,
        "duration_ms": 30000,
        "duration_api_ms": 0,
        "session_id": "a1103c07-922",
        "result": text,
    }
    payload.update(extra)
    return payload


def _922_feed(state: ClaudeStreamState, payload: dict) -> list:
    return translate_claude_event(
        _decode_event(payload), title="claude", state=state, factory=state.factory
    )


def _922_latched_logs(logs: list) -> list:
    return [
        r for r in logs if r["event"] == "claude.rate_limit_action_required_latched"
    ]


def test_922_channelo_verbatim_latches(clean_action_latch, clean_reset_latch) -> None:
    from structlog.testing import capture_logs

    from untether.runners.claude import _parse_action_required_cap

    assert _parse_action_required_cap(_922_CHANNELO_TEXT) == "Fable"
    with capture_logs() as logs:
        _922_feed(ClaudeStreamState(), _922_result(_922_CHANNELO_TEXT))
    assert clean_action_latch["default"][1:] == ("Fable", "model")
    (rec,) = _922_latched_logs(logs)
    assert rec["source"] == "result_text"
    assert rec["model"] == "Fable"
    assert rec["kind"] == "model"
    # Field values only — never the error text.
    assert _922_CHANNELO_TEXT not in str(rec)


@pytest.mark.parametrize("k_suffix", _922_K_VARIANTS)
@pytest.mark.parametrize(("cap", "model", "kind", "title_prefix"), _922_HEADLESS_CAPS)
def test_922_headless_variants_parse(
    cap: str, model: str, kind: str, title_prefix: str, k_suffix: str
) -> None:
    from untether.runners.claude import (
        _classify_action_required_cap,
        _format_action_required_title,
        _parse_action_required_cap,
    )

    text = f"{cap} Switch to another model{k_suffix} to continue."
    assert _parse_action_required_cap(text) == model
    assert _classify_action_required_cap(text) == (model, kind, "result_text")
    title = _format_action_required_title(model, kind)
    assert title.startswith(title_prefix)
    assert title.endswith("switch with /model or manage usage credits on claude.ai")
    assert "Model limit" not in title or kind == "model"


@pytest.mark.parametrize(
    ("text", "model", "kind"),
    [
        (_ACTION_CAP_TEXT, "Fable 5", "model"),
        ("You've reached your Fable limit. /model to switch models.", "Fable", "model"),
        (
            "You're out of usage credits. Run /usage-credits to keep using "
            "Opus 5.5 or /model to switch models.",
            "",
            "credits",
        ),
        (
            "You've hit your team's shared budget. /model to switch models.",
            "",
            "team_budget",
        ),
        (
            "You've hit your monthly spend limit. Run /usage-credits to manage your "
            "limit and keep using Opus 5.5 or switch models to continue this chat.",
            "",
            "spend",
        ),
    ],
)
def test_922_interactive_wording_still_latches(
    text: str, model: str, kind: str
) -> None:
    """The older (interactive-branch) wording keeps working."""
    from untether.runners.claude import _classify_action_required_cap

    assert _classify_action_required_cap(text) == (model, kind, "result_text")


@pytest.mark.parametrize(
    "text",
    [
        "You've hit your session limit · resets 7:50pm (Australia/Melbourne)",
        "API Error: Usage credits required for 1M context · turn on usage credits "
        "at claude.ai/settings/usage?from=cc_cli_limit_message",
        "Opus 5.5 doesn't support auto mode. Switch models with /model to change this.",
        "Switch to another model to continue.",
        "",
        None,
        # #1238: time-based heads without the remedy stay #692's.
        "You've hit your weekly limit · resets Nov 25, 5pm (Australia/Melbourne)",
        "You've hit your Fable limit · resets Nov 25, 5pm (Australia/Melbourne)",
        # Admin configuration, not a cap the user can act on.
        "Your seat type doesn't include Opus 5.5. Switch to another model to continue.",
        "This service is disabled for your org. Switch to another model to continue.",
        "Your usage allocation has been disabled by your admin. Switch to another "
        "model to continue.",
        "Your group's usage limit is set to $0. Switch to another model to continue.",
    ],
)
def test_922_fail_closed(text: str | None) -> None:
    from untether.runners.claude import (
        _classify_action_required_cap,
        _parse_action_required_cap,
    )

    assert _parse_action_required_cap(text) is None
    assert _classify_action_required_cap(text) is None


_1238_RESETS = " · resets Nov 25, 5pm (Australia/Melbourne)"


@pytest.mark.parametrize("k_suffix", _922_K_VARIANTS)
def test_1238_fable_plan_limit_wording_latches(
    k_suffix: str, clean_action_latch, clean_reset_latch
) -> None:
    """CLI 2.1.323+ headless Fable cap: the shared rate-limit head plus the
    plan-limit remedy."""
    from structlog.testing import capture_logs

    from untether.runners.claude import _classify_action_required_cap

    text = (
        f"You've hit your Fable limit{_1238_RESETS}. "
        f"Switch to another model{k_suffix} to continue."
    )
    assert _classify_action_required_cap(text) == ("Fable", "model", "result_text")
    with capture_logs() as logs:
        _922_feed(ClaudeStreamState(), _922_result(text))
    (rec,) = _922_latched_logs(logs)
    assert (rec["source"], rec["kind"], rec["model"]) == (
        "result_text",
        "model",
        "Fable",
    )


# Every head the CLI 2.1.327 plan-limit builder can put the remedy on.
_1238_PLAN_LIMIT_HEADS = (
    ("Fable limit", ("Fable", "model")),
    ("team's pooled group budget", ("", "team_budget")),
    ("monthly spend limit", ("", "spend")),
    ("channel's monthly spend limit", ("", "spend")),
    ("individual spend limit", ("", "spend")),
    ("org's monthly spend limit", ("", "spend")),
    ("channel's monthly usage limit", ("", "usage_limit")),
    ("individual usage limit", ("", "usage_limit")),
    ("org's monthly usage limit", ("", "usage_limit")),
    # Time-based windows and generic limits: never this class.
    ("usage limit", None),
    ("limit", None),
    ("5-hour limit", None),
    ("weekly limit", None),
    ("Opus limit", None),
    ("Sonnet limit", None),
)


@pytest.mark.parametrize(("name", "expected"), _1238_PLAN_LIMIT_HEADS)
def test_1238_no_limit_name_is_a_model(
    name: str, expected: tuple[str, str] | None
) -> None:
    from untether.runners.claude import _classify_action_required_cap

    text = (
        f"You've hit your {name}{_1238_RESETS}. Switch to another model, or manage "
        "usage credits at https://claude.ai/settings/usage, to continue."
    )
    got = _classify_action_required_cap(text)
    assert got == (None if expected is None else (*expected, "result_text"))


def test_922_structured_api_error_latches_without_text(
    clean_action_latch, clean_reset_latch
) -> None:
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        _922_feed(
            ClaudeStreamState(),
            _922_result(
                "some future wording",
                api_error="model_requires_usage_credits",
                api_error_code="credits_required",
                api_error_status=429,
            ),
        )
    assert clean_action_latch["default"][1:] == ("", "model")
    (rec,) = _922_latched_logs(logs)
    assert rec["source"] == "api_error"
    assert rec["api_error"] == "model_requires_usage_credits"
    assert rec["api_error_code"] == "credits_required"
    assert rec["api_error_status"] == 429


def test_922_structured_kind_keeps_the_text_subject(clean_action_latch) -> None:
    """Structured detection, text still names the cap."""
    from untether.runners.claude import _classify_action_required_cap

    assert _classify_action_required_cap(
        "You're out of usage credits. Switch to another model to continue.",
        api_error="model_requires_usage_credits",
    ) == ("", "credits", "api_error")


def test_922_api_error_code_credits_required_latches(
    clean_action_latch, clean_reset_latch
) -> None:
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        _922_feed(
            ClaudeStreamState(),
            _922_result("API Error: 429", api_error_code="credits_required"),
        )
    assert clean_action_latch
    (rec,) = _922_latched_logs(logs)
    assert rec["source"] == "api_error_code"


def test_922_long_context_api_error_never_latches(
    clean_action_latch, clean_reset_latch
) -> None:
    _922_feed(
        ClaudeStreamState(),
        _922_result(
            _922_CHANNELO_TEXT,
            api_error="long_context_credits_required",
            api_error_code="credits_required",
        ),
    )
    assert clean_action_latch == {}


def test_922_odd_structured_types_decode(clean_action_latch, clean_reset_latch) -> None:
    """A type change upstream must never drop the result line; the odd values
    are ignored and the text decides."""
    from structlog.testing import capture_logs

    state = ClaudeStreamState()
    events = _922_feed(
        state,
        _922_result("boom", api_error_status="429", api_error=5, api_error_code=["x"]),
    )
    assert events  # the result line still decoded and completed the run
    assert clean_action_latch == {}

    with capture_logs() as logs:
        _922_feed(
            ClaudeStreamState(),
            _922_result(
                _922_CHANNELO_TEXT,
                api_error_status="429",
                api_error=5,
                api_error_code=["x"],
            ),
        )
    (rec,) = _922_latched_logs(logs)
    assert rec["source"] == "result_text"
    assert rec["api_error"] is None
    assert rec["api_error_status"] is None


def test_922_rejected_event_after_new_wording_shows_remedy(
    clean_action_latch, clean_reset_latch
) -> None:
    _922_feed(ClaudeStreamState(), _922_result(_922_CHANNELO_TEXT))
    state = ClaudeStreamState()
    events = _922_feed(state, _REJECTED_NO_RESET)
    title = events[0].action.title
    assert title == (
        "⛔ Fable limit reached — may not clear on a timer; "
        "switch with /model or manage usage credits on claude.ai"
    )
    assert "/usage-credits" not in title
    assert "waiting to retry" not in title


def test_922_rejected_event_names_the_cap_kind(
    clean_action_latch, clean_reset_latch
) -> None:
    _922_feed(
        ClaudeStreamState(),
        _922_result(
            "You're out of usage credits. Switch to another model to continue."
        ),
    )
    events = _922_feed(ClaudeStreamState(), _REJECTED_NO_RESET)
    assert events[0].action.title.startswith("⛔ Usage credits used up — ")


def test_922_seven_day_overage_included_without_reset_is_action_required(
    clean_action_latch, clean_reset_latch
) -> None:
    """Decision 3: mirrors the CLI's own credits classifier."""
    state = ClaudeStreamState()
    events = _translate(
        state,
        _real_rate_limit_event(
            status="rejected",
            resetsAt=None,
            rateLimitType="seven_day_overage_included",
            overageDisabledReason=None,
            unifiedWindows=None,
        ),
    )
    assert events[0].action.title.startswith("⛔ Model limit reached")


def test_922_seven_day_overage_included_with_reset_keeps_the_clock(
    clean_action_latch, clean_reset_latch
) -> None:
    import time as _time

    state = ClaudeStreamState()
    events = _translate(
        state,
        _real_rate_limit_event(
            status="rejected",
            resetsAt=int(_time.time()) + 600,
            rateLimitType="seven_day_overage_included",
            overageDisabledReason=None,
        ),
    )
    title = events[0].action.title
    assert title.startswith("⏳ Rate limited until")
    assert "(~10 min)" in title


# ---------------------------------------------------------------------------
# #696 — pre-result post_result_idle.tick reports MEASURED pending state
# ---------------------------------------------------------------------------


def _log_kwargs(logger: _RecordingLogger, event: str) -> list[dict]:
    """Every kwargs payload logged under ``event``, in order."""
    return [kw for _lvl, name, kw in logger.records if name == event]


async def _run_pre_result_watchdog(
    monkeypatch, *, sid: str, channel_id: int
) -> _RecordingLogger:
    """Drive ``_post_result_idle_watchdog`` far enough to emit one pre-result
    tick, then cancel. Shared by the two #696 tests."""
    from untether.runners.claude import ClaudeRunner
    from untether.runners.run_options import EngineRunOptions, apply_run_options
    from untether.utils.paths import reset_run_channel_id, set_run_channel_id

    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value=sid))
    # Pre-result: the first ``result`` event has NOT landed.
    state.result_received_at = None

    real_sleep = anyio.sleep

    async def fast_sleep(s: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr("untether.runners.claude.anyio.sleep", fast_sleep)

    class _FakeStdin:
        async def aclose(self) -> None:  # pragma: no cover - never reached
            pass

    logger = _RecordingLogger()
    runner = ClaudeRunner(claude_cmd="claude")
    token = set_run_channel_id(channel_id)
    try:
        with apply_run_options(EngineRunOptions(loop_enabled=False)):
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    runner._post_result_idle_watchdog,
                    state,
                    _FakeStdin(),
                    anyio.Event(),
                    logger,
                    600.0,
                )
                with anyio.move_on_after(2.0):
                    while not _log_kwargs(logger, "claude.post_result_idle.tick"):
                        await real_sleep(0)
                tg.cancel_scope.cancel()
    finally:
        reset_run_channel_id(token)
    return logger


@pytest.mark.anyio
async def test_696_pre_result_tick_reports_measured_pending_ask(monkeypatch) -> None:
    """#696: a pre-result tick MUST measure pending_asks/pending_requests.

    Before the fix the ``armed_at is None`` branch emitted both as literal
    ``0`` while the post-result branch computed them — so a session sitting
    on a visibly pending approval keyboard logged zeros every 30s and read
    as a presenter/runner desync.
    """
    from untether.runners.claude import _PENDING_ASK_REQUESTS, _REQUEST_TO_SESSION

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    sid = "pre-result-pending-session"
    # One pending control request and one pending ask owned by this session
    # — the shape of a plan-mode approval wait.
    _REQUEST_TO_SESSION["req_ctrl_1"] = sid
    _REQUEST_TO_SESSION["req_ask_1"] = sid
    _PENDING_ASK_REQUESTS["req_ask_1"] = (4242, "Which option?")
    # A third request owned by a DIFFERENT session must not be counted.
    _REQUEST_TO_SESSION["req_other"] = "some-other-session"

    try:
        logger = await _run_pre_result_watchdog(monkeypatch, sid=sid, channel_id=4242)
    finally:
        _REQUEST_TO_SESSION.clear()
        _PENDING_ASK_REQUESTS.clear()

    ticks = _log_kwargs(logger, "claude.post_result_idle.tick")
    assert ticks, "pre-result tick must still fire"
    tick = ticks[0]
    assert tick["armed"] is False, "this must be the pre-result branch"
    assert tick["session_id"] == sid
    # Load-bearing: measured, not literal zero, and scoped to this session.
    assert tick["pending_requests"] == 2
    assert tick["pending_asks"] == 1


@pytest.mark.anyio
async def test_696_pre_result_tick_zero_when_nothing_pending(monkeypatch) -> None:
    """#696 negative control: a genuinely idle pre-result tick still reads 0.

    Guards against the fix turning every pre-result tick into a false
    "waiting on the user" marker.
    """
    from untether.runners.claude import _PENDING_ASK_REQUESTS, _REQUEST_TO_SESSION

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    logger = await _run_pre_result_watchdog(
        monkeypatch, sid="pre-result-idle", channel_id=4243
    )

    tick = _log_kwargs(logger, "claude.post_result_idle.tick")[0]
    assert tick["armed"] is False
    assert tick["pending_requests"] == 0
    assert tick["pending_asks"] == 0


# ---------------------------------------------------------------------------
# #699 — one subcountdown_exit liveness line per subcountdown
# ---------------------------------------------------------------------------


class _ReapAfterPollsProc:
    """Subprocess stub whose ``returncode`` flips to 0 after N reads.

    Distinct from ``_FakeProc`` above, which holds a fixed returncode: these
    tests need a subprocess that is alive on entry and reaped mid-loop, which
    is the fast-reap shape #699 is about.
    """

    def __init__(self, pid: int = 987654, exit_after: int = 1) -> None:
        self.pid = pid
        self._exit_after = exit_after
        self._reads = 0
        self._returncode: int | None = None

    @property
    def returncode(self) -> int | None:
        rc = self._returncode
        self._reads += 1
        if self._reads > self._exit_after:
            self._returncode = 0
        return rc


@pytest.mark.anyio
async def test_699_short_subcountdown_emits_exit_line() -> None:
    """#699: a subcountdown shorter than the 30s tick throttle MUST still
    emit exactly one liveness line.

    Three subcountdowns on nsd (15s / 20s / 10s) each computed ``cpu_active``
    several times and discarded every one, because the only exits to a log
    line were the ~30s throttled ``subcountdown_tick`` and the one-shot
    ``limbo_detected``. That blackout blocked #689's Linux-collateral
    verification for 7 of 12 audit passes.
    """
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    runner = ClaudeRunner(claude_cmd="claude")
    runner._subcountdown_poll_interval_s = 0.01

    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="short-subcountdown"))
    state.result_received_at = time.monotonic()

    logger = _RecordingLogger()
    proc = _ReapAfterPollsProc(exit_after=1)

    reason = await runner._post_result_subcountdown(
        state=state,
        proc=proc,
        run_logger=logger,
        timeout_s=600.0,
        stream=None,
        session_id="short-subcountdown",
        limbo_grace_s=0.0,
        bg_max_hold_s=0.0,
    )

    assert reason == "subprocess_exited_during_subcountdown"

    # The 30s throttled tick did NOT fire — precisely the blackout #699
    # describes, and the reason the exit line has to exist.
    assert not _log_kwargs(logger, "claude.post_result_idle.subcountdown_tick")

    exits = _log_kwargs(logger, "claude.post_result_idle.subcountdown_exit")
    assert len(exits) == 1, "exactly one exit line per subcountdown"
    line = exits[0]
    assert line["exit_reason"] == "subprocess_exited"
    assert line["session_id"] == "short-subcountdown"
    assert line["pid"] == proc.pid
    assert line["polls"] >= 1
    assert line["in_limbo"] is False
    # No prev_diag on a single poll, so the verdict is legitimately unknown.
    assert line["cpu_active"] is None
    assert line["tree_active"] is None


@pytest.mark.anyio
async def test_699_subcountdown_exit_carries_last_liveness_verdict(
    monkeypatch,
) -> None:
    """#699: the exit line carries the LAST computed cpu/tree verdict.

    This is the sample previously computed per-poll and thrown away —
    without it, #689's ``demonstrably_busy`` gate is unobservable on any
    subcountdown that ends inside 30s.
    """
    from untether.runners.claude import (
        _PENDING_ASK_REQUESTS,
        _REQUEST_TO_SESSION,
        ClaudeRunner,
    )
    from untether.utils.proc_diag import ProcessDiag

    _REQUEST_TO_SESSION.clear()
    _PENDING_ASK_REQUESTS.clear()

    monkeypatch.setattr(
        "untether.utils.proc_diag.collect_proc_diag",
        lambda pid: ProcessDiag(pid=pid, alive=True, cpu_utime=1, cpu_stime=0),
    )
    monkeypatch.setattr(
        "untether.utils.proc_diag.is_cpu_active", lambda prev, curr: True
    )
    monkeypatch.setattr(
        "untether.utils.proc_diag.is_tree_cpu_active", lambda prev, curr: False
    )

    runner = ClaudeRunner(claude_cmd="claude")
    runner._subcountdown_poll_interval_s = 0.01

    state = ClaudeStreamState()
    state.factory.started(ResumeToken(engine="claude", value="busy-subcountdown"))
    state.result_received_at = time.monotonic()

    logger = _RecordingLogger()
    # Exit on the 3rd poll so prev_diag exists and a real verdict is computed.
    proc = _ReapAfterPollsProc(exit_after=3)

    await runner._post_result_subcountdown(
        state=state,
        proc=proc,
        run_logger=logger,
        timeout_s=600.0,
        stream=None,
        session_id="busy-subcountdown",
        limbo_grace_s=0.0,
        bg_max_hold_s=0.0,
    )

    line = _log_kwargs(logger, "claude.post_result_idle.subcountdown_exit")[0]
    assert line["cpu_active"] is True
    assert line["tree_active"] is False
    assert line["exit_reason"] == "subprocess_exited"
    assert line["polls"] >= 2


# ---------------------------------------------------------------------------
# #792 — system/api_retry: surface CLI back-offs as an expected wait
# ---------------------------------------------------------------------------


def _api_retry(
    *,
    attempt: int = 2,
    max_retries: int = 10,
    retry_delay_ms: int = 8000,
    error_status: int | None = 529,
    error: object = "overloaded",
    no_response: dict | None = None,
) -> dict:
    payload: dict = {
        "type": "system",
        "subtype": "api_retry",
        "attempt": attempt,
        "max_retries": max_retries,
        "retry_delay_ms": retry_delay_ms,
        "error_status": error_status,
        "error": error,
    }
    if no_response is not None:
        payload["no_response"] = no_response
    return payload


def test_api_retry_renders_note_and_latches_expected_wait() -> None:
    state = ClaudeStreamState()
    events = _translate(state, _api_retry())
    assert len(events) == 2
    assert all(isinstance(e, ActionEvent) for e in events)
    assert events[0].action.kind == "note"
    assert events[0].action.title == (
        "🔁 API error 529 (overloaded) — retrying in 8s (attempt 2/10)"
    )
    assert events[1].phase == "completed"
    assert state.awaiting_api_retry() is True
    remaining = state.api_retry_wait_until - time.monotonic()
    assert 7.0 <= remaining <= 8.0
    assert state.api_retry_count == 1
    assert state.api_retry_total_s == 8.0
    # A back-off is not a quota throttle — the rate-limit latch stays clear.
    assert state.awaiting_rate_limit_retry() is False
    assert state.rate_limit_count == 0


def test_api_retry_sequence_updates_one_action() -> None:
    """One updating note per retry sequence, not one line per attempt; a
    fresh sequence (attempt resets) gets its own note."""
    state = ClaudeStreamState()
    ids = [
        _translate(state, _api_retry(attempt=n, retry_delay_ms=1000))[0].action.id
        for n in (1, 2, 3)
    ]
    assert len(set(ids)) == 1
    later = _translate(state, _api_retry(attempt=1, retry_delay_ms=1000))
    assert later[0].action.id != ids[0]
    assert state.api_retry_count == 4
    assert state.api_retry_total_s == 4.0


def test_api_retry_without_http_status_wording() -> None:
    state = ClaudeStreamState()
    events = _translate(
        state,
        _api_retry(attempt=1, retry_delay_ms=5000, error_status=None, error="unknown"),
    )
    assert events[0].action.title == (
        "🔁 API unreachable — retrying in 5s (attempt 1/10)"
    )


def test_api_retry_no_response_wording_and_latch() -> None:
    """``no_response``: the attempt got no headers inside the first-byte
    window; the retry may wait ``retry_wait_ms`` for headers, so the
    expected-wait latch covers delay + that window."""
    state = ClaudeStreamState()
    events = _translate(
        state,
        _api_retry(
            attempt=1,
            max_retries=1,
            retry_delay_ms=2000,
            error_status=None,
            error="unknown",
            no_response={"waited_ms": 45000, "retry_wait_ms": 90000},
        ),
    )
    assert events[0].action.title == (
        "🔁 No response from API after 45s — retrying in 2s (attempt 1/1)"
    )
    remaining = state.api_retry_wait_until - time.monotonic()
    assert 91.0 <= remaining <= 92.0


def test_api_retry_latch_expires() -> None:
    state = ClaudeStreamState()
    _translate(state, _api_retry(retry_delay_ms=20))
    assert state.awaiting_api_retry() is True
    time.sleep(0.05)
    assert state.awaiting_api_retry() is False


def test_api_retry_logs_info_and_warns_on_final_attempt() -> None:
    state = ClaudeStreamState()
    with structlog.testing.capture_logs() as logs:
        _translate(state, _api_retry(attempt=2, max_retries=10))
        final = _translate(state, _api_retry(attempt=10, max_retries=10))
    entries = [e for e in logs if e.get("event") == "claude.api_retry"]
    assert [e["log_level"] for e in entries] == ["info", "warning"]
    assert entries[0]["attempt"] == 2
    assert entries[0]["max_retries"] == 10
    assert entries[0]["retry_delay_ms"] == 8000
    assert entries[0]["error_status"] == 529
    # The final attempt is flagged on screen too.
    assert final[1].level == "warning"


def test_api_retry_object_error_does_not_break_title() -> None:
    state = ClaudeStreamState()
    events = _translate(state, _api_retry(error_status=500, error={"message": "boom"}))
    assert events[0].action.title == (
        "🔁 API error 500 — retrying in 8s (attempt 2/10)"
    )


# ───── #925 (rc20) — Untether owns the schedule: PreToolUse hooks ──────


def _loop_settings(monkeypatch, **loop_kwargs) -> None:
    """Serve a ``[loop]`` block to every settings reader the #925 code uses
    (``runners.claude`` binds ``load_settings_if_exists`` at import;
    ``loop_scheduler`` imports it from ``settings`` at call time)."""
    import untether.settings as settings_mod
    from untether.settings import LoopSettings

    settings = types.SimpleNamespace(loop=LoopSettings(**loop_kwargs))

    def _load():
        return settings, Path("untether.toml")

    monkeypatch.setattr(claude_runner, "load_settings_if_exists", _load)
    monkeypatch.setattr(settings_mod, "load_settings_if_exists", _load)


def _hook_callback_event(
    callback_id: str,
    tool_name: str,
    tool_input: dict,
    *,
    tool_use_id: str = "toolu_hook1",
    request_id: str = "req-hook-1",
    session_id: str = "sess-925",
) -> claude_schema.StreamJsonMessage:
    """The G1-probed ``hook_callback`` control_request shape (CLI 2.1.289)."""
    return _decode_event(
        {
            "type": "control_request",
            "request_id": request_id,
            "request": {
                "subtype": "hook_callback",
                "callback_id": callback_id,
                "input": {
                    "session_id": session_id,
                    "hook_event_name": "PreToolUse",
                    "tool_name": tool_name,
                    "tool_input": tool_input,
                    "tool_use_id": tool_use_id,
                },
                "tool_use_id": tool_use_id,
            },
        }
    )


def _seed_loop_state(session_id: str = "sess-925") -> ClaudeStreamState:
    state = ClaudeStreamState()
    state.factory._resume = ResumeToken(engine="claude", value=session_id)
    state.first_user_message_text = "schedule a tick"
    return state


def _deny_reason(output: dict) -> str:
    hso = output["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse"
    assert hso["permissionDecision"] == "deny"
    return hso["permissionDecisionReason"]


@pytest.mark.anyio
class TestLoopHookOwnership:
    """#925 D-A..D-C and §14.3 (D1 = A): CronCreate / CronDelete PreToolUse
    hooks on every control-channel spawn; Loop mode read at callback time."""

    @pytest.fixture(autouse=True)
    def _cleanup(self):
        from untether import loop_scheduler

        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    @pytest.fixture
    def _set_chat(self):
        from untether.utils.paths import reset_run_channel_id, set_run_channel_id

        token = set_run_channel_id(9250)
        try:
            yield 9250
        finally:
            reset_run_channel_id(token)

    @pytest.fixture
    def _loop_on(self):
        from untether.runners.run_options import EngineRunOptions, apply_run_options

        with apply_run_options(EngineRunOptions(loop_enabled=True)):
            yield

    @pytest.fixture
    def _loop_off(self):
        from untether.runners.run_options import EngineRunOptions, apply_run_options

        with apply_run_options(EngineRunOptions(loop_enabled=False)):
            yield

    @pytest.fixture
    async def _scheduler(self):
        from untether import loop_scheduler

        async def _noop(*args, **kwargs):
            return None

        class _Transport:
            async def send(self, **_):
                return None

            async def edit(self, **_):
                return None

            async def delete(self, _ref):
                return None

        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop, _Transport(), 1)
            try:
                yield
            finally:
                tg.cancel_scope.cancel()

    # ── initialize.hooks ────────────────────────────────────────────────

    @staticmethod
    def _init_hooks(runner: ClaudeRunner, state: ClaudeStreamState):
        payload = runner.stdin_payload("hi", None, state=state)
        assert payload is not None
        init = json.loads(payload.decode().splitlines()[0])
        assert init["request"]["subtype"] == "initialize"
        return init["request"]["hooks"]

    @pytest.mark.usefixtures("_loop_on")
    def test_stdin_payload_registers_loop_hooks_when_loop_on(self) -> None:
        runner = ClaudeRunner(claude_cmd="claude", permission_mode="plan")
        state = ClaudeStreamState()
        hooks = self._init_hooks(runner, state)
        assert hooks == {
            "PreToolUse": [
                {
                    "matcher": "CronCreate",
                    "hookCallbackIds": ["ut_loop_cron_create"],
                    "timeout": 30,
                },
                {
                    "matcher": "CronDelete",
                    "hookCallbackIds": ["ut_loop_cron_delete"],
                    "timeout": 30,
                },
            ]
        }
        assert state.loop_hooks_registered is True

    @pytest.mark.usefixtures("_loop_off")
    def test_stdin_payload_registers_hooks_when_loop_off(self) -> None:
        """§13b amendment 4: under D1 = A hooks ride on every spawn."""
        runner = ClaudeRunner(claude_cmd="claude", permission_mode="default")
        hooks = self._init_hooks(runner, ClaudeStreamState())
        assert [h["matcher"] for h in hooks["PreToolUse"]] == [
            "CronCreate",
            "CronDelete",
        ]

    @pytest.mark.usefixtures("_loop_on")
    def test_stdin_payload_hooks_none_when_own_schedule_false(
        self, monkeypatch
    ) -> None:
        _loop_settings(monkeypatch, own_schedule=False)
        runner = ClaudeRunner(claude_cmd="claude", permission_mode="plan")
        state = ClaudeStreamState()
        assert self._init_hooks(runner, state) is None
        assert state.loop_hooks_registered is False

    def test_p_mode_has_no_stdin_payload(self) -> None:
        runner = ClaudeRunner(claude_cmd="claude")
        assert runner.stdin_payload("hi", None, state=ClaudeStreamState()) is None

    # ── ut_loop_cron_create ──────────────────────────────────────────────

    @pytest.mark.usefixtures("_loop_on", "_set_chat", "_scheduler")
    async def test_hook_callback_cron_create_registers_and_denies(
        self, monkeypatch
    ) -> None:
        from untether import loop_scheduler

        _loop_settings(
            monkeypatch,
            enabled=False,
            max_iterations=2,
            max_total_duration_hours=1,
            expiry_days=2,
        )
        state = _seed_loop_state()
        events = translate_claude_event(
            _hook_callback_event(
                "ut_loop_cron_create",
                "CronCreate",
                {"cron": "*/1 * * * *", "prompt": "tick", "recurring": True},
                tool_use_id="toolu_x",
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert events == []
        pending = loop_scheduler.pending_for_chat(9250)
        assert len(pending) == 1
        entry = pending[0]
        assert entry.max_iterations == 2
        assert entry.max_total_duration_hours == 1
        assert entry.tool_use_id == "toolu_x"
        assert entry.resume_token == "sess-925"
        ((req_id, callback_id, output, decision),) = state.hook_callback_queue
        assert (req_id, callback_id, decision) == (
            "req-hook-1",
            "ut_loop_cron_create",
            "deny",
        )
        reason = _deny_reason(output)
        assert entry.token in reason
        assert "every minute" in reason
        assert "at most 2 iterations / 1 h" in reason
        assert f'CronDelete with id "{entry.token}"' in reason
        # Not auto-approved — answered only by the hook drain.
        assert "req-hook-1" not in state.auto_approve_queue

    @pytest.mark.usefixtures("_loop_on", "_set_chat", "_scheduler")
    async def test_hook_before_assistant_event_registers_once(self) -> None:
        from untether import loop_scheduler

        state = _seed_loop_state()
        tool_input = {"cron": "*/5 * * * *", "prompt": "poll", "recurring": True}
        translate_claude_event(
            _hook_callback_event(
                "ut_loop_cron_create", "CronCreate", tool_input, tool_use_id="tu_o1"
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        translate_claude_event(
            _decode_event(_make_tool_use_event("CronCreate", "tu_o1", tool_input)),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert len(loop_scheduler.pending_for_chat(9250)) == 1

    @pytest.mark.usefixtures("_loop_on", "_set_chat", "_scheduler")
    async def test_assistant_event_before_hook_registers_once(self) -> None:
        """G4 (2.1.289): the assistant line arrived ~20 ms before the hook."""
        from untether import loop_scheduler

        state = _seed_loop_state()
        tool_input = {"cron": "*/5 * * * *", "prompt": "poll", "recurring": True}
        translate_claude_event(
            _decode_event(_make_tool_use_event("CronCreate", "tu_o2", tool_input)),
            title="claude",
            state=state,
            factory=state.factory,
        )
        token = loop_scheduler.pending_for_chat(9250)[0].token
        translate_claude_event(
            _hook_callback_event(
                "ut_loop_cron_create", "CronCreate", tool_input, tool_use_id="tu_o2"
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert len(loop_scheduler.pending_for_chat(9250)) == 1
        assert token in _deny_reason(state.hook_callback_queue[0][2])

    @pytest.mark.usefixtures("_loop_on", "_set_chat", "_scheduler")
    async def test_hook_callback_invalid_cron_denies_fail_closed(self) -> None:
        from untether import loop_scheduler

        state = _seed_loop_state()
        translate_claude_event(
            _hook_callback_event(
                "ut_loop_cron_create",
                "CronCreate",
                {"cron": "not a cron", "prompt": "tick"},
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert loop_scheduler.pending_for_chat(9250) == []
        _, _, output, decision = state.hook_callback_queue[0]
        assert decision == "deny"
        assert "could not schedule" in _deny_reason(output)

    @pytest.mark.usefixtures("_loop_on", "_set_chat")
    async def test_hook_callback_scheduler_not_installed_denies(self) -> None:
        state = _seed_loop_state()
        translate_claude_event(
            _hook_callback_event(
                "ut_loop_cron_create",
                "CronCreate",
                {"cron": "*/5 * * * *", "prompt": "tick"},
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        _, _, output, decision = state.hook_callback_queue[0]
        assert decision == "deny"
        assert "not installed" in _deny_reason(output)

    @pytest.mark.usefixtures("_loop_on", "_set_chat", "_scheduler")
    async def test_hook_decision_exception_fails_closed(self, monkeypatch) -> None:
        """§13 amendment 5: a throwing CronCreate decision still denies; a
        throwing CronDelete decision falls back to passthrough."""

        def _boom(*_a, **_k):
            raise RuntimeError("boom")

        monkeypatch.setattr(claude_runner, "_register_cron_from_input", _boom)
        state = _seed_loop_state()
        translate_claude_event(
            _hook_callback_event(
                "ut_loop_cron_create",
                "CronCreate",
                {"cron": "*/5 * * * *", "prompt": "tick"},
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        _, _, output, decision = state.hook_callback_queue[0]
        assert decision == "deny"
        assert "could not schedule" in _deny_reason(output)

        monkeypatch.setattr(claude_runner, "_loop_hook_decision", _boom)
        translate_claude_event(
            _hook_callback_event(
                "ut_loop_cron_delete",
                "CronDelete",
                {"id": "ut_loop_deadbeef"},
                request_id="req-del-boom",
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert state.hook_callback_queue[1][2:] == ({}, "passthrough")

    @pytest.mark.usefixtures("_loop_off", "_set_chat", "_scheduler")
    async def test_hook_callback_cron_create_loop_off_denies_with_guidance(
        self,
    ) -> None:
        from untether import loop_scheduler

        state = _seed_loop_state()
        translate_claude_event(
            _hook_callback_event(
                "ut_loop_cron_create",
                "CronCreate",
                {"cron": "*/1 * * * *", "prompt": "job deadbeef", "recurring": True},
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert loop_scheduler.pending_for_chat(9250) == []
        _, _, output, decision = state.hook_callback_queue[0]
        assert decision == "deny"
        reason = _deny_reason(output)
        assert "/config" in reason
        assert "/at" in reason
        assert claude_runner._LOOP_CRON_ID_RE.search(reason) is None

    @pytest.mark.usefixtures("_loop_off", "_set_chat", "_scheduler")
    async def test_hook_callback_cron_create_one_shot_loop_off_denied(self) -> None:
        from untether import loop_scheduler

        state = _seed_loop_state()
        translate_claude_event(
            _hook_callback_event(
                "ut_loop_cron_create",
                "CronCreate",
                {"cron": "30 15 4 10 *", "prompt": "say hello", "recurring": False},
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert loop_scheduler.active_count() == 0
        assert state.hook_callback_queue[0][3] == "deny"

    @pytest.mark.usefixtures("_set_chat", "_scheduler")
    @pytest.mark.parametrize("trigger", ["webhook:gh", "cron:nightly"])
    async def test_hook_callback_cron_create_unattended_denied(self, trigger) -> None:
        """#1576: a cron / webhook run never registers a loop, even with Loop
        mode on (its fires would run attended, in the chat's mode)."""
        from untether import loop_scheduler
        from untether.runners.run_options import EngineRunOptions, apply_run_options

        state = _seed_loop_state()
        with apply_run_options(
            EngineRunOptions(loop_enabled=True, unattended_trigger=trigger)
        ):
            translate_claude_event(
                _hook_callback_event(
                    "ut_loop_cron_create",
                    "CronCreate",
                    {"cron": "*/5 * * * *", "prompt": "do it", "recurring": True},
                ),
                title="claude",
                state=state,
                factory=state.factory,
            )
        assert loop_scheduler.active_count() == 0
        _, _, output, decision = state.hook_callback_queue[0]
        assert decision == "deny"
        reason = _deny_reason(output)
        assert "unattended" in reason
        assert claude_runner._LOOP_CRON_ID_RE.search(reason) is None

    @pytest.mark.usefixtures("_set_chat", "_scheduler")
    async def test_loop_off_decision_reads_global_hot_reload(self, monkeypatch) -> None:
        """No per-chat override: the global ``[loop] enabled`` is read when
        the callback arrives, not at spawn."""
        from untether import loop_scheduler

        state = _seed_loop_state()
        _loop_settings(monkeypatch, enabled=False)
        translate_claude_event(
            _hook_callback_event(
                "ut_loop_cron_create",
                "CronCreate",
                {"cron": "*/5 * * * *", "prompt": "tick"},
                tool_use_id="tu_g1",
                request_id="r1",
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert loop_scheduler.active_count() == 0
        _loop_settings(monkeypatch, enabled=True)
        translate_claude_event(
            _hook_callback_event(
                "ut_loop_cron_create",
                "CronCreate",
                {"cron": "*/5 * * * *", "prompt": "tick"},
                tool_use_id="tu_g2",
                request_id="r2",
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert loop_scheduler.active_count() == 1
        reasons = [_deny_reason(q[2]) for q in state.hook_callback_queue]
        assert "Loop mode is off" in reasons[0]
        assert "Untether is running this schedule" in reasons[1]

    @pytest.mark.usefixtures("_loop_on", "_set_chat", "_scheduler")
    async def test_hook_callback_kill_switch_at_callback_time_passthrough(
        self, monkeypatch
    ) -> None:
        from untether import loop_scheduler

        _loop_settings(monkeypatch, own_schedule=False)
        state = _seed_loop_state()
        translate_claude_event(
            _hook_callback_event(
                "ut_loop_cron_create",
                "CronCreate",
                {"cron": "*/5 * * * *", "prompt": "tick"},
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert state.hook_callback_queue[0][2:] == ({}, "passthrough")
        assert loop_scheduler.active_count() == 0

    # ── ut_loop_cron_delete ──────────────────────────────────────────────

    @staticmethod
    def _register_tick(token_session: str = "sess-925", tool_use_id: str = "tu-del"):
        from untether import loop_scheduler

        return loop_scheduler.register_pending_cron(
            session_id=token_session,
            tool_use_id=tool_use_id,
            cron_expression="*/5 * * * *",
            prompt="tick",
            recurring=True,
            chat_id=9250,
        )

    @pytest.mark.usefixtures("_loop_on", "_set_chat", "_scheduler")
    async def test_observe_cron_delete_ut_token_cancels_with_hooks_registered(
        self,
    ) -> None:
        """Live R20-925d (CLI 2.1.289): the CLI validates the job id BEFORE
        PreToolUse hooks, so the ``ut_loop_cron_delete`` callback never
        arrives for a ``ut_loop_`` id and the CLI answers the tool with
        "No scheduled job…". The tool_use observer must stop the loop even
        with the hooks registered; the error result is harmless."""
        from structlog.testing import capture_logs

        from untether import loop_scheduler

        state = _seed_loop_state()
        state.loop_hooks_registered = True
        token = self._register_tick()
        with capture_logs() as logs:
            translate_claude_event(
                _decode_event(
                    _make_tool_use_event("CronDelete", "tu-d1", {"id": token})
                ),
                title="claude",
                state=state,
                factory=state.factory,
            )
            assert loop_scheduler.active_count() == 0
            translate_claude_event(
                _decode_event(
                    _make_tool_result_event(
                        "tu-d1",
                        f"<tool_use_error>No scheduled job with id '{token}'"
                        "</tool_use_error>",
                        is_error=True,
                    )
                ),
                title="claude",
                state=state,
                factory=state.factory,
            )
        cancelled = [e for e in logs if e["event"] == "loop.cancelled"]
        assert len(cancelled) == 1
        assert cancelled[0]["reason"] == "cron_delete"
        assert not [e for e in logs if e["event"] == "loop.cron_delete_foreign_token"]
        assert not [e for e in logs if e.get("log_level") in ("warning", "error")]
        assert state.hook_callback_queue == []

    @pytest.mark.usefixtures("_loop_on", "_set_chat", "_scheduler")
    async def test_hook_callback_after_observer_stop_says_stopped(self) -> None:
        """If a later CLI does send the callback after the observer stopped
        the loop, the same tool_use gets "stopped", not "No active loop"."""
        from structlog.testing import capture_logs

        from untether import loop_scheduler

        state = _seed_loop_state()
        state.loop_hooks_registered = True
        token = self._register_tick()
        with capture_logs() as logs:
            translate_claude_event(
                _decode_event(
                    _make_tool_use_event("CronDelete", "tu-d1", {"id": token})
                ),
                title="claude",
                state=state,
                factory=state.factory,
            )
            translate_claude_event(
                _hook_callback_event(
                    "ut_loop_cron_delete",
                    "CronDelete",
                    {"id": token},
                    tool_use_id="tu-d1",
                ),
                title="claude",
                state=state,
                factory=state.factory,
            )
        assert loop_scheduler.active_count() == 0
        _, _, output, decision = state.hook_callback_queue[0]
        assert decision == "deny"
        assert _deny_reason(output) == f"Untether stopped loop {token}."
        assert len([e for e in logs if e["event"] == "loop.cancelled"]) == 1
        # A different CronDelete of the already-stopped token.
        translate_claude_event(
            _hook_callback_event(
                "ut_loop_cron_delete",
                "CronDelete",
                {"id": token},
                tool_use_id="tu-d2",
                request_id="req-again",
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert _deny_reason(state.hook_callback_queue[1][2]) == (
            f"No active Untether loop {token} in this session."
        )

    @pytest.mark.usefixtures("_loop_on", "_set_chat", "_scheduler")
    async def test_hook_callback_cron_delete_ut_token_cancels_and_denies(
        self,
    ) -> None:
        """Hook first (or alone): the callback stops the loop; the observer
        seeing the same tool_use later is a no-op."""
        from structlog.testing import capture_logs

        from untether import loop_scheduler

        state = _seed_loop_state()
        state.loop_hooks_registered = True
        token = self._register_tick()
        with capture_logs() as logs:
            translate_claude_event(
                _hook_callback_event(
                    "ut_loop_cron_delete",
                    "CronDelete",
                    {"id": token},
                    tool_use_id="tu-d1",
                ),
                title="claude",
                state=state,
                factory=state.factory,
            )
            assert loop_scheduler.active_count() == 0
            translate_claude_event(
                _decode_event(
                    _make_tool_use_event("CronDelete", "tu-d1", {"id": token})
                ),
                title="claude",
                state=state,
                factory=state.factory,
            )
        _, _, output, decision = state.hook_callback_queue[0]
        assert decision == "deny"
        assert _deny_reason(output) == f"Untether stopped loop {token}."
        cancelled = [e for e in logs if e["event"] == "loop.cancelled"]
        assert len(cancelled) == 1
        assert cancelled[0]["reason"] == "cron_delete"
        assert not [e for e in logs if e["event"] == "loop.cron_delete_foreign_token"]

    @pytest.mark.usefixtures("_loop_off", "_set_chat", "_scheduler")
    async def test_observe_cron_delete_ut_token_stops_even_with_loop_off(
        self,
    ) -> None:
        """A loop created while Loop mode was on can still be stopped by
        CronDelete after the chat turns Loop mode off."""
        from untether import loop_scheduler

        state = _seed_loop_state()
        state.loop_hooks_registered = True
        token = self._register_tick()
        translate_claude_event(
            _decode_event(_make_tool_use_event("CronDelete", "tu-off", {"id": token})),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert loop_scheduler.active_count() == 0

    @pytest.mark.parametrize("loop_mode", [True, False])
    @pytest.mark.usefixtures("_set_chat", "_scheduler")
    async def test_hook_callback_cron_delete_upstream_id_passthrough(
        self, loop_mode
    ) -> None:
        """A real CLI job id is deleted natively (in both modes — the Loop-off
        case is ``test_hook_callback_cron_delete_loop_off_passthrough``)."""
        from untether.runners.run_options import EngineRunOptions, apply_run_options

        state = _seed_loop_state()
        with apply_run_options(EngineRunOptions(loop_enabled=loop_mode)):
            translate_claude_event(
                _hook_callback_event(
                    "ut_loop_cron_delete", "CronDelete", {"id": "6a9af2cb"}
                ),
                title="claude",
                state=state,
                factory=state.factory,
            )
        assert state.hook_callback_queue[0][2:] == ({}, "passthrough")

    @pytest.mark.usefixtures("_loop_off", "_set_chat", "_scheduler")
    async def test_hook_callback_cron_delete_loop_off_passthrough(self) -> None:
        state = _seed_loop_state()
        translate_claude_event(
            _hook_callback_event(
                "ut_loop_cron_delete", "CronDelete", {"id": "abcd1234"}
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert state.hook_callback_queue[0][2:] == ({}, "passthrough")

    # ── deny text vs the bind regex, the -p fallback ─────────────────────

    @pytest.mark.parametrize(
        "prompt",
        [
            "tick",
            "check job deadbeef and report",
            "Scheduled recurring job 0123abcd",
            "Scheduled one-shot task 0123abcd",
            "x" * 300,
        ],
    )
    @pytest.mark.usefixtures("_loop_on", "_set_chat", "_scheduler")
    async def test_deny_reason_never_matches_bind_regex(self, prompt) -> None:
        from untether import loop_scheduler

        token = loop_scheduler.register_pending_cron(
            session_id="sess-925",
            tool_use_id=f"tu-{len(prompt)}-{prompt[:4]}",
            cron_expression="*/5 * * * *",
            prompt=prompt,
            recurring=True,
            chat_id=9250,
        )
        reason = claude_runner._loop_deny_reason(token)
        assert claude_runner._LOOP_CRON_ID_RE.search(reason) is None
        hook_error = f"PreToolUse:CronCreate hook error: {reason}"
        assert claude_runner._LOOP_CRON_ID_RE.search(hook_error) is None
        assert (
            claude_runner._LOOP_CRON_ID_RE.search(claude_runner._LOOP_OFF_DENY_REASON)
            is None
        )

    @pytest.mark.usefixtures("_loop_on", "_set_chat", "_scheduler")
    async def test_observe_cron_delete_ut_token_cancels(self) -> None:
        """``-p`` mode (no hooks): the observer stops an Untether token."""
        from untether import loop_scheduler

        state = _seed_loop_state()
        assert state.loop_hooks_registered is False
        token = loop_scheduler.register_pending_cron(
            session_id="sess-925",
            tool_use_id="tu-p",
            cron_expression="*/5 * * * *",
            prompt="tick",
            recurring=True,
            chat_id=9250,
        )
        translate_claude_event(
            _decode_event(_make_tool_use_event("CronDelete", "tu-p-d", {"id": token})),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert loop_scheduler.active_count() == 0

    # ── #925 review: CronDelete only stops this session's own loops ──────

    @pytest.mark.parametrize(
        ("owner_session", "owner_chat"),
        [("sess-other", 9250), ("sess-other", 4242)],
        ids=["same-chat-other-session", "other-chat"],
    )
    @pytest.mark.usefixtures("_loop_on", "_set_chat", "_scheduler")
    async def test_hook_callback_cron_delete_foreign_token_denied(
        self, owner_session: str, owner_chat: int
    ) -> None:
        from structlog.testing import capture_logs

        from untether import loop_scheduler

        state = _seed_loop_state()  # caller: sess-925 in chat 9250
        state.loop_hooks_registered = True
        token = loop_scheduler.register_pending_cron(
            session_id=owner_session,
            tool_use_id="tu-foreign",
            cron_expression="*/5 * * * *",
            prompt="tick",
            recurring=True,
            chat_id=owner_chat,
        )
        with capture_logs() as logs:
            translate_claude_event(
                _hook_callback_event(
                    "ut_loop_cron_delete", "CronDelete", {"id": token}
                ),
                title="claude",
                state=state,
                factory=state.factory,
            )
        assert loop_scheduler.active_count() == 1
        _, _, output, decision = state.hook_callback_queue[0]
        assert decision == "deny"
        # Same text as an unknown token: the model learns nothing about
        # another session's loops.
        assert _deny_reason(output) == (
            f"No active Untether loop {token} in this session."
        )
        foreign = [e for e in logs if e["event"] == "loop.cron_delete_foreign_token"]
        assert foreign and foreign[0]["loop"] == token
        assert not [e for e in logs if e["event"] == "loop.cancelled"]

    @pytest.mark.usefixtures("_loop_on", "_set_chat", "_scheduler")
    async def test_observe_cron_delete_foreign_token_not_cancelled(self) -> None:
        """``-p`` mode (no hooks): a token from another session is ignored."""
        from untether import loop_scheduler

        state = _seed_loop_state()
        token = loop_scheduler.register_pending_cron(
            session_id="sess-other",
            tool_use_id="tu-p-foreign",
            cron_expression="*/5 * * * *",
            prompt="tick",
            recurring=True,
            chat_id=9250,
        )
        translate_claude_event(
            _decode_event(_make_tool_use_event("CronDelete", "tu-p-fd", {"id": token})),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert loop_scheduler.active_count() == 1

    @pytest.mark.usefixtures("_loop_on", "_set_chat", "_scheduler")
    async def test_observe_cron_delete_foreign_upstream_id_not_cancelled(
        self,
    ) -> None:
        """A CLI job id bound to another session's loop isn't this
        session's to stop (the CLI would answer "No scheduled job")."""
        from untether import loop_scheduler

        state = _seed_loop_state()
        loop_scheduler.register_pending_cron(
            session_id="sess-other",
            tool_use_id="tu-up-foreign",
            cron_expression="*/5 * * * *",
            prompt="tick",
            recurring=True,
            chat_id=9250,
        )
        loop_scheduler.bind_upstream_id("tu-up-foreign", "abcdef12")
        translate_claude_event(
            _decode_event(
                _make_tool_use_event("CronDelete", "tu-up-fd", {"id": "abcdef12"})
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert loop_scheduler.active_count() == 1

    @pytest.mark.usefixtures("_loop_on", "_set_chat", "_scheduler")
    async def test_denied_cron_create_tool_result_does_not_bind(self) -> None:
        from untether import loop_scheduler

        state = _seed_loop_state()
        tool_input = {"cron": "*/5 * * * *", "prompt": "poll", "recurring": True}
        translate_claude_event(
            _decode_event(_make_tool_use_event("CronCreate", "tu_den", tool_input)),
            title="claude",
            state=state,
            factory=state.factory,
        )
        translate_claude_event(
            _decode_event(
                _make_tool_result_event(
                    "tu_den",
                    "PreToolUse:CronCreate hook error: see job deadbeef",
                    is_error=True,
                )
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        entry = loop_scheduler.pending_for_chat(9250)[0]
        assert entry.upstream_cron_id is None
        assert loop_scheduler.cron_suppressed_until("sess-925") is None

    # ── auto-approve invariant (§13 amendment 6) ─────────────────────────

    def test_only_loop_hook_ids_are_intercepted(self) -> None:
        state = _seed_loop_state()
        event = _decode_event(
            {
                "type": "control_request",
                "request_id": "req-other-hook",
                "request": {
                    "subtype": "hook_callback",
                    "callback_id": "some_sdk_hook",
                    "input": {"tool_input": {"cron": "* * * * *"}},
                },
            }
        )
        assert (
            translate_claude_event(
                event, title="claude", state=state, factory=state.factory
            )
            == []
        )
        assert "req-other-hook" in state.auto_approve_queue
        assert state.hook_callback_queue == []
        assert (
            frozenset({"ut_loop_cron_create", "ut_loop_cron_delete"})
            == claude_runner._LOOP_HOOK_IDS
        )


# ───── #925 §14.3 / §14.4 — native-fire detector and wake cap ──────────


def _wake_turn(state: ClaudeStreamState, *, followup: bool = False) -> None:
    """Open a live follow-up turn the way ``translate`` does after a result:
    an unknown command uuid → ``scheduled_wakeup``; an injected one →
    ``followup``."""
    uuid = f"cmd-{state.turn + 1}"
    if followup:
        state.injected_commands[uuid] = time.monotonic()
    state.pending_command_uuid = uuid
    claude_runner._open_followup_turn(state, state.factory)
    state.turn_open = False


class TestNativeFireAndWakeCap:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        from untether import loop_scheduler

        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    @pytest.mark.parametrize("enabled", [True, False])
    def test_native_cron_fire_marks_suppression_and_closes_idle(
        self, monkeypatch, enabled
    ) -> None:
        """A wake turn with no ScheduleWakeup seen is a CLI cron fire; the
        suppression mark is gated on ``_NATIVE_FIRE_SUPPRESSION_ENABLED``
        (13b amendment 2) — log-only when it is off."""
        from structlog.testing import capture_logs

        from untether import loop_scheduler

        monkeypatch.setattr(claude_runner, "_NATIVE_FIRE_SUPPRESSION_ENABLED", enabled)
        state = _seed_loop_state("sess-native")
        noted: list[str] = []
        monkeypatch.setattr(loop_scheduler, "note_cli_cron_fire", noted.append)
        with capture_logs() as logs:
            _wake_turn(state)
        assert noted == ["sess-native"]  # #1773
        assert state.turn_detail.get("source") == "cron"
        assert state.wake_chain_turns == 0  # a cron fire isn't a wake chain
        fires = [e for e in logs if e["event"] == "claude.turn.native_cron_fire"]
        assert len(fires) == 1
        assert fires[0]["suppress"] is enabled
        until = loop_scheduler.cron_suppressed_until("sess-native")
        if enabled:
            assert until is not None
            assert until - time.time() == pytest.approx(
                loop_scheduler.CLI_CRON_MAX_AGE_S, abs=60
            )
            assert state.cron_suppress_close_pending is True
        else:
            assert until is None
            assert state.cron_suppress_close_pending is False

    def test_wake_turn_after_schedule_wakeup_not_treated_as_cron(self) -> None:
        from untether import loop_scheduler

        state = _seed_loop_state("sess-sw")
        translate_claude_event(
            _decode_event(
                _make_tool_use_event("ScheduleWakeup", "tu_sw", {"delaySeconds": 120})
            ),
            title="claude",
            state=state,
            factory=state.factory,
        )
        assert state.schedule_wakeup_seen is True
        _wake_turn(state)
        assert "source" not in state.turn_detail
        assert state.wake_chain_turns == 1
        assert loop_scheduler.cron_suppressed_until("sess-sw") is None
        assert state.cron_suppress_close_pending is False

    def test_native_fire_detector_inert_when_own_schedule_false(
        self, monkeypatch
    ) -> None:
        from untether import loop_scheduler

        _loop_settings(monkeypatch, own_schedule=False)
        state = _seed_loop_state("sess-ks")
        _wake_turn(state)
        assert state.turn_detail.get("source") == "cron"  # logging allowed
        assert loop_scheduler.cron_suppressed_until("sess-ks") is None
        assert state.cron_suppress_close_pending is False

    def test_native_fire_first_resumed_turn_not_seen(self) -> None:
        """13b amendment 1 (F4): the resurrected job's first fire is the
        resumed run's own first turn, which never goes through
        ``_open_followup_turn`` — the detector only sees a later fire."""
        from untether import loop_scheduler

        state = _seed_loop_state("sess-f4")
        state.resumed = True
        # Turn 1 (the stray tick) is the run's first result: no follow-up
        # turn opened, nothing detected.
        assert loop_scheduler.cron_suppressed_until("sess-f4") is None
        _wake_turn(state, followup=False)  # the next fire while still open
        assert loop_scheduler.cron_suppressed_until("sess-f4") is not None

    def test_wake_cap_resets_on_followup_turn(self) -> None:
        state = _seed_loop_state("sess-wc")
        state.schedule_wakeup_seen = True
        state.wake_cap = 2
        _wake_turn(state)
        _wake_turn(state)
        assert claude_runner._wake_cap_reached(state)
        _wake_turn(state, followup=True)
        assert state.wake_chain_turns == 0
        assert not claude_runner._wake_cap_reached(state)

    def test_wake_cap_close_reason_label_and_stopped_clean(self) -> None:
        from untether.background_status import _CLOSE_REASONS
        from untether.runner_bridge import _wake_cap_notice
        from untether.runners.claude import _STOPPED_CLEAN_REASONS

        for reason in ("wake_cap", "loop_fire", "cron_suppressed"):
            assert reason in _STOPPED_CLEAN_REASONS
        assert _CLOSE_REASONS["wake_cap"] == "self-paced wake-up limit reached"
        assert _CLOSE_REASONS["loop_fire"] == "loop iteration due"
        assert "limit reached (3 wake-ups)" in _wake_cap_notice(3)
        assert "wake-ups)" not in _wake_cap_notice(None)

    @pytest.mark.parametrize("own_schedule", [True, False])
    def test_wake_cap_from_config_and_disabled_when_own_schedule_false(
        self, monkeypatch, own_schedule
    ) -> None:
        _loop_settings(monkeypatch, max_iterations=7, own_schedule=own_schedule)
        runner = ClaudeRunner(claude_cmd="claude", permission_mode="plan")
        state = runner.new_state("hi", None)
        assert state.wake_cap == (7 if own_schedule else None)
        # -p mode: never capped.
        p_state = ClaudeRunner(claude_cmd="claude").new_state("hi", None)
        assert p_state.wake_cap is None

    @pytest.mark.parametrize("loop_mode", [True, False])
    @pytest.mark.anyio
    async def test_own_schedule_false_restores_rc19_in_both_modes(
        self, monkeypatch, loop_mode
    ) -> None:
        """§13b amendment 6: no hooks, no Loop-off deny, no detector
        suppression (logging allowed), no wake cap — in both Loop modes."""
        from untether import loop_scheduler
        from untether.runners.run_options import EngineRunOptions, apply_run_options
        from untether.utils.paths import reset_run_channel_id, set_run_channel_id

        _loop_settings(monkeypatch, own_schedule=False)
        chat_token = set_run_channel_id(9251)
        try:
            with apply_run_options(EngineRunOptions(loop_enabled=loop_mode)):
                runner = ClaudeRunner(claude_cmd="claude", permission_mode="plan")
                state = runner.new_state("hi", None)
                payload = runner.stdin_payload("hi", None, state=state)
                init = json.loads(payload.decode().splitlines()[0])
                assert init["request"]["hooks"] is None
                assert state.wake_cap is None
                state.factory._resume = ResumeToken(engine="claude", value="s-ks")
                # A callback from a spawn that predates the switch: passthrough.
                translate_claude_event(
                    _hook_callback_event(
                        "ut_loop_cron_create",
                        "CronCreate",
                        {"cron": "*/5 * * * *", "prompt": "tick"},
                    ),
                    title="claude",
                    state=state,
                    factory=state.factory,
                )
                assert state.hook_callback_queue[0][2:] == ({}, "passthrough")
                _wake_turn(state)
                assert loop_scheduler.cron_suppressed_until("s-ks") is None
                env = runner.env(state=state)
                assert env is not None
                assert "CLAUDE_CODE_DISABLE_CRON" not in env
        finally:
            reset_run_channel_id(chat_token)


# ───── #926 (rc20) — resume suppressed sessions with DISABLE_CRON ───────


class TestCronSuppressedSpawn:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        from untether import loop_scheduler

        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    @staticmethod
    def _suppress(session_id: str, seconds: float = 3600.0) -> None:
        from untether import loop_scheduler

        loop_scheduler.mark_cron_suppressed(
            session_id, "6a9af2cb", until=time.time() + seconds, source="test"
        )

    def test_env_sets_disable_cron_for_suppressed_resume(self) -> None:
        self._suppress("sess-sup")
        runner = ClaudeRunner(claude_cmd="claude", permission_mode="plan")
        resume = ResumeToken(engine="claude", value="sess-sup")
        state = runner.new_state("hi", resume)
        assert state.cron_suppressed_until is not None
        env = runner.env(state=state)
        assert env is not None
        assert env["CLAUDE_CODE_DISABLE_CRON"] == "1"

    def test_env_no_disable_cron_fresh_session(self) -> None:
        self._suppress("sess-sup")
        runner = ClaudeRunner(claude_cmd="claude", permission_mode="plan")
        state = runner.new_state("hi", None)
        env = runner.env(state=state) or {}
        assert "CLAUDE_CODE_DISABLE_CRON" not in env

    def test_env_no_disable_cron_unsuppressed_resume(self) -> None:
        runner = ClaudeRunner(claude_cmd="claude", permission_mode="plan")
        state = runner.new_state("hi", ResumeToken(engine="claude", value="clean"))
        assert state.cron_suppressed_until is None
        assert "CLAUDE_CODE_DISABLE_CRON" not in (runner.env(state=state) or {})

    def test_env_no_disable_cron_p_mode(self) -> None:
        self._suppress("sess-sup")
        runner = ClaudeRunner(claude_cmd="claude")  # no permission mode → -p
        state = runner.new_state("hi", ResumeToken(engine="claude", value="sess-sup"))
        assert state.cron_suppressed_until is None
        assert "CLAUDE_CODE_DISABLE_CRON" not in (runner.env(state=state) or {})

    def test_disable_cron_overrides_inherited_value(self, monkeypatch) -> None:
        monkeypatch.setenv("CLAUDE_CODE_DISABLE_CRON", "0")
        self._suppress("sess-sup")
        runner = ClaudeRunner(claude_cmd="claude", permission_mode="plan")
        state = runner.new_state("hi", ResumeToken(engine="claude", value="sess-sup"))
        assert runner.env(state=state)["CLAUDE_CODE_DISABLE_CRON"] == "1"

    def test_env_disable_cron_stops_after_suppression_expiry(self) -> None:
        """§13 amendment 5: only while ``cron_suppressed_until > now``."""
        from untether import loop_scheduler

        self._suppress("sess-exp", seconds=3600)
        runner = ClaudeRunner(claude_cmd="claude", permission_mode="plan")
        resume = ResumeToken(engine="claude", value="sess-exp")
        state = runner.new_state("hi", resume)
        assert runner.env(state=state)["CLAUDE_CODE_DISABLE_CRON"] == "1"
        # The record lapses: a later spawn runs with the scheduler on, and a
        # stale state value no longer applies either.
        loop_scheduler._CRON_SUPPRESSED["sess-exp"] = {"6a9af2cb": time.time() - 1}
        later = runner.new_state("hi", resume)
        assert later.cron_suppressed_until is None
        assert "CLAUDE_CODE_DISABLE_CRON" not in (runner.env(state=later) or {})
        state.cron_suppressed_until = time.time() - 1
        assert "CLAUDE_CODE_DISABLE_CRON" not in (runner.env(state=state) or {})

    def test_cron_suppressed_note_emitted_once_at_init(self) -> None:
        state = ClaudeStreamState()
        state.cron_suppressed_until = time.time() + 3600
        init = _decode_event(
            {
                "type": "system",
                "subtype": "init",
                "session_id": "sess-note",
                "cwd": "/tmp",
                "model": "claude",
                "tools": [],
                "permissionMode": "plan",
            }
        )
        first = translate_claude_event(
            init, title="claude", state=state, factory=state.factory
        )
        notes = [
            e
            for e in first
            if isinstance(e, ActionEvent) and "scheduling is off" in e.action.title
        ]
        assert len(notes) == 2  # started + completed
        assert notes[-1].level == "info"
        assert "/new" in notes[-1].action.title
        again = translate_claude_event(
            init, title="claude", state=state, factory=state.factory
        )
        assert not any(
            isinstance(e, ActionEvent) and "scheduling is off" in e.action.title
            for e in again
        )

    def test_no_note_without_suppression(self) -> None:
        state = ClaudeStreamState()
        init = _decode_event(
            {
                "type": "system",
                "subtype": "init",
                "session_id": "sess-none",
                "cwd": "/tmp",
                "model": "claude",
                "tools": [],
            }
        )
        events = translate_claude_event(
            init, title="claude", state=state, factory=state.factory
        )
        assert not any(
            isinstance(e, ActionEvent) and "scheduling is off" in e.action.title
            for e in events
        )


@pytest.mark.anyio
async def test_1120_claude_trigger_run_env_has_run_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1120: the `env -i` wrap carries UNTETHER_TRIGGER / UNTETHER_RUN_ID for
    a trigger run and neither for an attended one."""
    from untether.context import RunContext
    from untether.utils.paths import reset_run_context, set_run_context

    seen: list[list[str]] = []

    class _Stop(Exception):
        pass

    def fake_manage_subprocess(cmd: list[str], *args: object, **kwargs: object):
        seen.append(list(cmd))
        raise _Stop

    monkeypatch.setattr(claude_runner, "manage_subprocess", fake_manage_subprocess)
    runner = ClaudeRunner(claude_cmd="claude", permission_mode="acceptEdits")

    for ctx in (RunContext(trigger_source="cron:daily", run_id="rid-1"), None):
        token = set_run_context(ctx)
        try:
            with contextlib.suppress(_Stop):
                async for _evt in runner.run_impl("hi", None):
                    pass
        finally:
            reset_run_context(token)

    trigger_cmd, attended_cmd = seen
    assert "UNTETHER_TRIGGER=cron:daily" in trigger_cmd
    assert "UNTETHER_RUN_ID=rid-1" in trigger_cmd
    assert not any(a.startswith("UNTETHER_RUN_ID=") for a in attended_cmd)
    assert not any(a.startswith("UNTETHER_TRIGGER=") for a in attended_cmd)


# ---------------------------------------------------------------------------
# #1123: per-result throttle deltas on usage["throttle"]
# ---------------------------------------------------------------------------


def _ok_result(session_id: str = "s1123") -> dict:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 1,
        "duration_ms": 10,
        "duration_api_ms": 5,
        "session_id": session_id,
        "result": "done",
    }


def _result_usage(events: list) -> dict:
    (completed,) = [e for e in events if isinstance(e, CompletedEvent)]
    return completed.usage or {}


def test_1123_rejected_rate_limit_rides_on_ok_result(clean_reset_latch) -> None:
    state = ClaudeStreamState()
    _translate(state, _REJECTED_NO_RESET)
    usage = _result_usage(_translate(state, _ok_result()))
    throttle = usage["throttle"]
    assert throttle["rate_limit_count"] >= 1
    assert throttle["rejected"] is True
    assert throttle["rate_limit_total_s"] > 0


def test_1123_throttle_reports_only_this_results_delta(clean_reset_latch) -> None:
    state = ClaudeStreamState()
    _translate(state, _REJECTED_NO_RESET)
    first = _result_usage(_translate(state, _ok_result()))
    assert first["throttle"]["rate_limit_count"] == 1
    # A clean second result in the same process reports nothing.
    assert "throttle" not in _result_usage(_translate(state, _ok_result()))
