from pathlib import Path, PureWindowsPath
from unittest.mock import patch

import anyio
import pytest

from untether.model import ActionEvent, CompletedEvent, ResumeToken, StartedEvent
from untether.runners.pi import (
    BACKEND,
    ENGINE,
    PiRunner,
    PiStreamState,
    _default_session_dir,
    translate_pi_event,
)
from untether.schemas import pi as pi_schema


def _load_fixture(name: str) -> list[pi_schema.PiEvent]:
    path = Path(__file__).parent / "fixtures" / name
    events: list[pi_schema.PiEvent] = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        try:
            decoded = pi_schema.decode_event(line)
        except Exception as exc:
            raise AssertionError(f"{name} contained unparseable line: {line}") from exc
        events.append(decoded)
    return events


def test_install_cmd_names_the_current_package() -> None:
    """#1301: npm deprecated `@mariozechner/pi-coding-agent`."""
    assert BACKEND.install_cmd == "npm install -g @earendil-works/pi-coding-agent"


def test_pi_resume_format_and_extract(tmp_path: Path) -> None:
    runner = PiRunner(
        extra_args=[],
        model=None,
        provider=None,
    )
    session_path = tmp_path / "session.jsonl"
    token = ResumeToken(engine=ENGINE, value=str(session_path))

    assert runner.format_resume(token) == f"`pi --session {session_path}`"
    assert runner.extract_resume(f"`pi --session {session_path}`") == token
    assert runner.extract_resume(f'pi --session "{session_path}"') == token
    assert runner.extract_resume("`codex resume sid`") is None

    spaced_path = tmp_path / "pi session.jsonl"
    spaced = ResumeToken(engine=ENGINE, value=str(spaced_path))
    assert runner.format_resume(spaced) == f'`pi --session "{spaced_path}"`'
    assert runner.extract_resume(f'`pi --session "{spaced_path}"`') == spaced


def test_translate_success_fixture() -> None:
    state = PiStreamState(resume=ResumeToken(engine=ENGINE, value="session.jsonl"))
    events: list = []
    # #1255: the run completes on agent_settled, which follows agent_end.
    for event in [*_load_fixture("pi_stream_success.jsonl"), pi_schema.AgentSettled()]:
        events.extend(translate_pi_event(event, title="pi", meta=None, state=state))

    assert isinstance(events[0], StartedEvent)
    started = next(evt for evt in events if isinstance(evt, StartedEvent))
    assert started.meta is None

    action_events = [evt for evt in events if isinstance(evt, ActionEvent)]
    assert len(action_events) == 4

    started_actions = {
        (evt.action.id, evt.phase): evt
        for evt in action_events
        if evt.phase == "started"
    }
    assert started_actions[("tool_1", "started")].action.kind == "command"
    write_action = started_actions[("tool_2", "started")].action
    assert write_action.kind == "file_change"
    assert write_action.detail["changes"][0]["path"] == "notes.md"

    completed_actions = {
        (evt.action.id, evt.phase): evt
        for evt in action_events
        if evt.phase == "completed"
    }
    assert completed_actions[("tool_1", "completed")].ok is True
    assert completed_actions[("tool_2", "completed")].ok is True

    completed = next(evt for evt in events if isinstance(evt, CompletedEvent))
    assert events[-1] == completed
    assert completed.ok is True
    assert completed.resume == started.resume
    assert completed.answer == "Done. Added notes.md."


def test_started_event_gains_model_from_message_end_when_no_config_override() -> None:
    """#225: when no --model override and no pi.model in untether.toml,
    meta["model"] was empty and the footer showed only 'dir: pi-test'.
    Pi's message_end event carries the actual model (e.g. 'gpt-4o-mini');
    the runner now emits a supplementary StartedEvent so the footer picks
    it up via ProgressTracker.note_event's meta merge.
    """
    state = PiStreamState(resume=ResumeToken(engine=ENGINE, value="session.jsonl"))
    events: list = []
    # Simulate the default-config path: meta=None (no model available yet).
    for event in _load_fixture("pi_stream_success.jsonl"):
        events.extend(translate_pi_event(event, title="pi", meta=None, state=state))

    started_events = [evt for evt in events if isinstance(evt, StartedEvent)]
    # Two StartedEvents: the initial (from SessionHeader, meta=None) and the
    # supplementary (from message_end, meta={"model": ...}).
    assert len(started_events) == 2, f"got {len(started_events)}: {started_events!r}"
    assert started_events[0].meta is None
    assert started_events[1].meta is not None
    assert started_events[1].meta["model"] == "gpt-4o-mini"
    assert started_events[1].meta.get("provider") == "openai"
    # Same resume token on both — this is the same session.
    assert started_events[0].resume == started_events[1].resume
    # Latch prevents further supplementary StartedEvents on subsequent message_ends.
    assert state.jsonl_model_emitted is True


def test_started_event_skips_jsonl_model_when_config_model_present() -> None:
    """#225: when the user has set pi.model in config, meta already carries
    the model at SessionHeader time. Don't override with the JSONL-reported
    value (user-configured > engine-reported)."""
    state = PiStreamState(resume=ResumeToken(engine=ENGINE, value="session.jsonl"))
    events: list = []
    config_meta: dict = {"model": "user-configured-model", "provider": "openai"}
    for event in _load_fixture("pi_stream_success.jsonl"):
        events.extend(
            translate_pi_event(event, title="pi", meta=config_meta, state=state)
        )

    started_events = [evt for evt in events if isinstance(evt, StartedEvent)]
    # Only the initial StartedEvent — no supplementary emission.
    assert len(started_events) == 1
    assert started_events[0].meta == config_meta
    assert state.jsonl_model_emitted is False


def test_translate_error_fixture() -> None:
    state = PiStreamState(resume=ResumeToken(engine=ENGINE, value="session.jsonl"))
    events: list = []
    for event in [*_load_fixture("pi_stream_error.jsonl"), pi_schema.AgentSettled()]:
        events.extend(translate_pi_event(event, title="pi", meta=None, state=state))

    completed = next(evt for evt in events if isinstance(evt, CompletedEvent))
    assert completed.ok is False
    assert completed.error == "Upstream error"
    assert completed.answer == "Request failed."


def test_session_id_promotion_from_stdout() -> None:
    state = PiStreamState(
        resume=ResumeToken(engine=ENGINE, value="session.jsonl"),
        allow_id_promotion=True,
    )
    events = translate_pi_event(
        pi_schema.SessionHeader(
            id="ccd569e0-4e1b-4c7d-a981-637ed4107310",
            version=3,
            timestamp="2026-01-13T00:33:34.702Z",
            cwd="/tmp",
        ),
        title="pi",
        meta=None,
        state=state,
    )
    started = next(evt for evt in events if isinstance(evt, StartedEvent))
    assert started.resume.value == "ccd569e0-4e1b-4c7d-a981-637ed4107310"


def test_1264_sessions_started_together_get_different_tokens() -> None:
    """Pi ids are UUIDv7: two sessions 12 s apart share the first 8 hex
    (live, Pi 1.5.2), so the token must be the whole id."""
    tokens = []
    for sid in (
        "01a1f172-6e3b-77c3-8f00-000000000001",
        "01a1f172-9e4b-72cc-8f00-000000000002",
    ):
        state = PiStreamState(
            resume=ResumeToken(engine=ENGINE, value="/s/new.jsonl"),
            allow_id_promotion=True,
        )
        translate_pi_event(
            pi_schema.SessionHeader(id=sid, version=3, timestamp="t", cwd="/tmp"),
            title="pi",
            meta=None,
            state=state,
        )
        tokens.append(state.resume.value)
    assert tokens[0] != tokens[1]
    assert tokens[0] == "01a1f172-6e3b-77c3-8f00-000000000001"


def test_extract_resume_keeps_session_path(tmp_path: Path) -> None:
    session_path = tmp_path / "session.jsonl"
    runner = PiRunner(
        extra_args=[],
        model=None,
        provider=None,
    )
    token = runner.extract_resume(f"pi --session {session_path}")
    assert token is not None
    assert token.value == str(session_path)


@pytest.mark.anyio
async def test_run_keeps_resume_path(tmp_path: Path) -> None:
    session_path = tmp_path / "session.jsonl"
    runner = PiRunner(
        extra_args=[],
        model=None,
        provider=None,
    )
    seen_resume: ResumeToken | None = None

    async def run_stub(_prompt: str, resume: ResumeToken | None):
        nonlocal seen_resume
        seen_resume = resume
        yield CompletedEvent(
            engine=ENGINE,
            resume=resume,
            ok=True,
            answer="ok",
        )

    runner.run_impl = run_stub  # type: ignore[assignment]
    resume = ResumeToken(engine=ENGINE, value=str(session_path))
    async for _event in runner.run("test", resume):
        pass
    assert seen_resume is not None
    assert seen_resume.value == str(session_path)


@pytest.mark.anyio
async def test_run_serializes_same_session() -> None:
    runner = PiRunner(
        extra_args=[],
        model=None,
        provider=None,
    )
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
                resume=ResumeToken(engine=ENGINE, value="session.jsonl"),
                ok=True,
                answer="ok",
            )
        finally:
            in_flight -= 1

    runner.run_impl = run_stub  # type: ignore[assignment]

    async def drain(prompt: str, resume: ResumeToken | None) -> None:
        async for _event in runner.run(prompt, resume):
            pass

    token = ResumeToken(engine=ENGINE, value="session.jsonl")
    async with anyio.create_task_group() as tg:
        tg.start_soon(drain, "a", token)
        tg.start_soon(drain, "b", token)
        await anyio.lowlevel.checkpoint()
        gate.set()
    assert max_in_flight == 1


def test_session_path_prefers_run_base_dir(tmp_path: Path) -> None:
    runner = PiRunner(
        extra_args=[],
        model=None,
        provider=None,
    )
    project_cwd = Path("/project")
    session_root = tmp_path / "sessions"

    with (
        patch("untether.runners.pi.get_run_base_dir", return_value=project_cwd),
        patch(
            "untether.runners.pi._default_session_dir",
            return_value=session_root,
        ) as default_session_dir,
    ):
        session_path = runner._new_session_path()

    default_session_dir.assert_called_once_with(project_cwd)
    assert str(session_root) in session_path
    # #207: session dir is created with restrictive perms so other users on
    # shared hosts can't read Pi session JSONL.
    assert session_root.exists()
    assert (session_root.stat().st_mode & 0o777) == 0o700


def test_session_path_tightens_existing_dir_perms(tmp_path: Path) -> None:
    """#207: pre-existing dir with looser perms gets chmod'd to 0o700."""
    runner = PiRunner(extra_args=[], model=None, provider=None)
    project_cwd = Path("/project")
    session_root = tmp_path / "sessions"
    session_root.mkdir(mode=0o755)
    assert (session_root.stat().st_mode & 0o777) == 0o755

    with (
        patch("untether.runners.pi.get_run_base_dir", return_value=project_cwd),
        patch(
            "untether.runners.pi._default_session_dir",
            return_value=session_root,
        ),
    ):
        runner._new_session_path()

    assert (session_root.stat().st_mode & 0o777) == 0o700


def test_1300_child_gets_pi_folder_variables(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Untether reads both, so Pi must see the same folders."""
    from structlog.testing import capture_logs

    from untether.utils.env_policy import _reset_log_latch_for_tests

    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "agent"))
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", str(tmp_path / "s"))
    monkeypatch.setenv("ZZ_CANARY_SECRET", "leak-value")
    runner = PiRunner(extra_args=[], model=None, provider=None)
    state = runner.new_state("prompt", ResumeToken(engine=ENGINE, value="abc"))
    _reset_log_latch_for_tests()
    try:
        with capture_logs() as logs:
            env = runner.env(state=state)
            runner.env(state=state)
    finally:
        _reset_log_latch_for_tests()

    assert env is not None
    assert env["PI_CODING_AGENT_DIR"] == str(tmp_path / "agent")
    assert env["PI_CODING_AGENT_SESSION_DIR"] == str(tmp_path / "s")
    assert "ZZ_CANARY_SECRET" not in env
    dropped = [r for r in logs if r.get("event") == "env_policy.dropped"]
    assert len(dropped) == 1
    assert dropped[0]["engine"] == "pi"
    assert "ZZ_CANARY_SECRET" in dropped[0]["names"]
    assert "leak-value" not in repr(dropped)


@pytest.mark.parametrize("relative", [False, True])
def test_1300_new_session_goes_where_pi_looks_ids_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, relative: bool
) -> None:
    """With a custom session folder Pi searches only that folder, not its
    per-project subfolders, so a new session's file must be directly in it."""
    project = tmp_path / "project"
    custom = project / "sessions" if relative else tmp_path / "sessions"
    custom.mkdir(parents=True)
    custom.chmod(0o755)
    monkeypatch.setenv(
        "PI_CODING_AGENT_SESSION_DIR", "sessions" if relative else str(custom)
    )
    runner = PiRunner(extra_args=[], model=None, provider=None)
    with patch("untether.runners.pi.get_run_base_dir", return_value=project):
        session_path = runner._new_session_path()
        assert runner.check_resume_value(session_path) == session_path

    assert Path(session_path).parent == custom
    # The user's own folder keeps its permissions.
    assert (custom.stat().st_mode & 0o777) == 0o755


@pytest.mark.anyio
async def test_1300_model_label_and_login_check_follow_the_agent_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from untether.telegram.commands import stats
    from untether.telegram.engine_overrides import get_engine_default_model

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path))
    (tmp_path / "settings.json").write_text('{"defaultModel": "from-agent-dir"}')
    (tmp_path / "auth.json").write_text('{"a": {"type": "x"}, "b": {"type": "x"}}')
    monkeypatch.setattr(
        stats.shutil, "which", lambda cmd: "/bin/pi" if cmd == "pi" else None
    )

    assert get_engine_default_model("pi") == "from-agent-dir"
    assert any("2 provider(s)" in line for line in await stats.get_auth_status())


def test_session_path_sanitizes_windows_separators() -> None:
    cwd = PureWindowsPath("C:\\foo\\bar")
    session_dir = _default_session_dir(cwd)
    name = session_dir.name
    assert "\\" not in name
    assert ":" not in name


# ---------------------------------------------------------------------------
# Issue #147 — /continue should allow session ID promotion
# ---------------------------------------------------------------------------


def test_continue_allows_id_promotion() -> None:
    """new_state() with is_continue=True sets allow_id_promotion=True."""
    runner = PiRunner(extra_args=[], model=None, provider=None)
    continue_token = ResumeToken(engine=ENGINE, value="", is_continue=True)
    state = runner.new_state("prompt", continue_token)
    assert state.allow_id_promotion is True


def test_normal_resume_does_not_allow_id_promotion() -> None:
    """new_state() with a normal resume token keeps allow_id_promotion=False."""
    runner = PiRunner(extra_args=[], model=None, provider=None)
    resume_token = ResumeToken(engine=ENGINE, value="ses_existing")
    state = runner.new_state("prompt", resume_token)
    assert state.allow_id_promotion is False


def test_continue_session_id_promoted_from_header() -> None:
    """During /continue, SessionHeader promotes the session ID into resume token."""
    continue_token = ResumeToken(engine=ENGINE, value="", is_continue=True)
    state = PiStreamState(resume=continue_token, allow_id_promotion=True)

    events = translate_pi_event(
        pi_schema.SessionHeader(
            id="ccd569e0-4e1b-4c7d-a981-637ed4107310",
            version=3,
            timestamp="2026-01-13T00:33:34.702Z",
            cwd="/tmp",
        ),
        title="pi",
        meta=None,
        state=state,
    )
    started = next(e for e in events if isinstance(e, StartedEvent))
    assert started.resume.value == "ccd569e0-4e1b-4c7d-a981-637ed4107310"
    assert started.resume.value != ""


# ---------------------------------------------------------------------------
# #565 — surface Pi stderr / diagnose silent rc=0 no-agent_end exits
# ---------------------------------------------------------------------------


def _pi_runner() -> PiRunner:
    return PiRunner(extra_args=[], model=None, provider=None)


def test_stream_end_zero_events_reports_startup_failure() -> None:
    """#565: rc=0 with no translated events (state.started False) is a
    startup/early-exit crash, not a truncated stream — say so, and on a resumed
    run hint that the session may have failed to load (the real, transient cause
    behind the original report: MCP servers cold during resume rehydrate)."""
    runner = _pi_runner()
    state = PiStreamState(resume=ResumeToken(engine=ENGINE, value="session.jsonl"))
    # state.started stays False → Pi produced nothing.
    events = runner.stream_end_events(
        resume=ResumeToken(engine=ENGINE, value="session.jsonl"),
        found_session=None,
        state=state,
        stderr_lines=["Error: MCP server 'foo' failed to connect", "exiting"],
    )
    assert len(events) == 1
    completed = events[0]
    assert isinstance(completed, CompletedEvent)
    assert completed.ok is False
    assert "produced no events" in completed.error
    # resume was non-None → resumed hint present
    assert "failed to load on resume" in completed.error
    # stderr tail surfaced (the whole point of the fix)
    assert "MCP server 'foo' failed to connect" in completed.error


def test_stream_end_with_events_reports_truncated_stream() -> None:
    """#565: events were seen but no agent_end → keep the 'truncated stream'
    wording, not the zero-events startup message."""
    runner = _pi_runner()
    state = PiStreamState(resume=ResumeToken(engine=ENGINE, value="session.jsonl"))
    state.started = True  # at least one event translated
    events = runner.stream_end_events(
        resume=None,
        found_session=None,
        state=state,
        stderr_lines=None,
    )
    completed = events[0]
    assert isinstance(completed, CompletedEvent)
    assert "finished without an agent_end event" in completed.error
    assert "produced no events" not in completed.error


def test_stream_end_appends_stderr_excerpt_when_present() -> None:
    runner = _pi_runner()
    state = PiStreamState(resume=ResumeToken(engine=ENGINE, value="session.jsonl"))
    state.started = True
    events = runner.stream_end_events(
        resume=None,
        found_session=None,
        state=state,
        stderr_lines=["traceback line 1", "RuntimeError: kaboom"],
    )
    assert "RuntimeError: kaboom" in events[0].error


def test_build_args_resume_uses_session_path_verbatim() -> None:
    """#565 regression guard: the resume value passed to --session must be the
    session *path* Untether owns, NOT a mangled short id (the rejected fix A).
    """
    runner = _pi_runner()
    # Under Pi's own sessions folder for whoever runs the suite (#1064).
    path = str(Path.home() / ".pi/agent/sessions/--proj--/2026_abc.jsonl")
    token = ResumeToken(engine=ENGINE, value=path)
    state = PiStreamState(resume=token)
    args = runner.build_args("hello", token, state=state)
    assert "--session" in args
    assert args[args.index("--session") + 1] == path


# ---------------------------------------------------------------------------
# #460 — AutoRetry event translation
# ---------------------------------------------------------------------------


def _started_state() -> PiStreamState:
    state = PiStreamState(resume=ResumeToken(engine=ENGINE, value="session.jsonl"))
    state.started = True  # skip the implicit StartedEvent so we isolate actions
    return state


def test_auto_retry_start_translates_to_note_action() -> None:
    state = _started_state()
    events = translate_pi_event(
        pi_schema.AutoRetryStart(attempt=2, maxAttempts=5, delayMs=1500),
        title="pi",
        meta=None,
        state=state,
    )
    assert len(events) == 1
    evt = events[0]
    assert isinstance(evt, ActionEvent)
    assert evt.phase == "started"
    assert evt.action.kind == "note"
    assert evt.action.id == "retry_1"
    assert "attempt 2/5" in evt.action.title
    assert "~1.5s delay" in evt.action.title
    assert state.retry_action_id == "retry_1"


def test_auto_retry_start_omits_null_fields_gracefully() -> None:
    state = _started_state()
    events = translate_pi_event(
        pi_schema.AutoRetryStart(),
        title="pi",
        meta=None,
        state=state,
    )
    assert events[0].action.title == "retrying provider"


def test_auto_retry_end_success_completes_same_action() -> None:
    state = _started_state()
    translate_pi_event(
        pi_schema.AutoRetryStart(attempt=1), title="pi", meta=None, state=state
    )
    events = translate_pi_event(
        pi_schema.AutoRetryEnd(success=True), title="pi", meta=None, state=state
    )
    assert len(events) == 1
    evt = events[0]
    assert evt.phase == "completed"
    assert evt.ok is True
    assert evt.action.id == "retry_1"  # stable across start/end
    assert evt.action.title == "retry succeeded"
    assert state.retry_action_id is None


def test_auto_retry_end_failure_includes_final_error() -> None:
    state = _started_state()
    translate_pi_event(pi_schema.AutoRetryStart(), title="pi", meta=None, state=state)
    events = translate_pi_event(
        pi_schema.AutoRetryEnd(success=False, finalError="503 from provider"),
        title="pi",
        meta=None,
        state=state,
    )
    evt = events[0]
    assert evt.phase == "completed"
    assert evt.ok is False
    assert evt.action.title == "retry exhausted: 503 from provider"


def test_multiple_retries_have_stable_distinct_ids() -> None:
    state = _started_state()
    s1 = translate_pi_event(
        pi_schema.AutoRetryStart(attempt=1), title="pi", meta=None, state=state
    )
    e1 = translate_pi_event(
        pi_schema.AutoRetryEnd(success=False), title="pi", meta=None, state=state
    )
    s2 = translate_pi_event(
        pi_schema.AutoRetryStart(attempt=2), title="pi", meta=None, state=state
    )
    e2 = translate_pi_event(
        pi_schema.AutoRetryEnd(success=True), title="pi", meta=None, state=state
    )
    assert s1[0].action.id == "retry_1"
    assert e1[0].action.id == "retry_1"
    assert s2[0].action.id == "retry_2"
    assert e2[0].action.id == "retry_2"


_TOKEN_URL = "https://status.example.invalid/check?token=rc12FAKEtokenABC&user=x"


def test_1516_retry_error_text_is_url_redacted() -> None:
    state = _started_state()
    start = translate_pi_event(
        pi_schema.AutoRetryStart(attempt=1, errorMessage=f"503: see {_TOKEN_URL}"),
        title="pi",
        meta=None,
        state=state,
    )
    end = translate_pi_event(
        pi_schema.AutoRetryEnd(success=False, finalError=f"503: see {_TOKEN_URL}"),
        title="pi",
        meta=None,
        state=state,
    )
    for evt in (start[-1], end[-1]):
        shown = f"{evt.action.title} {evt.action.detail}"
        assert "rc12FAKEtokenABC" not in shown
        assert "status.example.invalid/check" in shown
    assert end[-1].action.title.startswith("retry exhausted: 503: see https://")


def test_1517_new_retry_start_closes_previous_retry_row() -> None:
    state = _started_state()
    translate_pi_event(
        pi_schema.AutoRetryStart(attempt=1, maxAttempts=3),
        title="pi",
        meta=None,
        state=state,
    )
    second = translate_pi_event(
        pi_schema.AutoRetryStart(attempt=2, maxAttempts=3),
        title="pi",
        meta=None,
        state=state,
    )
    assert [(e.phase, e.action.id) for e in second] == [
        ("completed", "retry_1"),
        ("started", "retry_2"),
    ]
    assert second[0].ok is False
    assert second[0].action.title == "retry attempt 1/3 failed"
    end = translate_pi_event(
        pi_schema.AutoRetryEnd(success=True), title="pi", meta=None, state=state
    )
    assert [(e.phase, e.action.id, e.ok) for e in end] == [
        ("completed", "retry_2", True)
    ]
    # A later, separate retry sequence closes nothing extra.
    again = translate_pi_event(
        pi_schema.AutoRetryStart(attempt=1), title="pi", meta=None, state=state
    )
    assert [(e.phase, e.action.id) for e in again] == [("started", "retry_3")]


# ---------------------------------------------------------------------------
# #1255 — Pi's run ends at agent_settled, not the first agent_end
# ---------------------------------------------------------------------------

_ERR_ASSISTANT = (
    '{"role":"assistant","content":[],"stopReason":"error",'
    '"errorMessage":"503 overloaded"}'
)
_OK_ASSISTANT = (
    '{"role":"assistant","content":[{"type":"text","text":"Retried answer"}],'
    '"stopReason":"stop"}'
)
_PAD = "__PAD__"


def _retry_stream(*, will_retry: bool, settled: bool) -> list[str]:
    """A provider error, Pi's auto-retry, then the good answer (json.md shapes)."""
    retry = ',"willRetry":true' if will_retry else ""
    done = ',"willRetry":false' if will_retry else ""
    lines = [
        '{"type":"session","version":3,"id":"s1","cwd":"/tmp"}',
        '{"type":"agent_start"}',
        f'{{"type":"message_end","message":{_ERR_ASSISTANT}}}',
        f'{{"type":"agent_end","messages":[{_ERR_ASSISTANT}]{retry}}}',
        '{"type":"auto_retry_start","attempt":1,"maxAttempts":3,"delayMs":10}',
        '{"type":"agent_start"}',
        _PAD,
        f'{{"type":"message_end","message":{_OK_ASSISTANT}}}',
        '{"type":"auto_retry_end","success":true,"attempt":1}',
        f'{{"type":"agent_end","messages":[{_OK_ASSISTANT}]{done}}}',
    ]
    if settled:
        lines.append('{"type":"agent_settled","aborted":false}')
    return lines


def _fake_pi(
    tmp_path: Path,
    lines: list[str],
    *,
    pad_lines: int = 0,
    rc: int = 0,
    stderr: str = "",
) -> Path:
    import sys

    script = tmp_path / "fake_pi"
    delta = '{"type":"message_update","assistantMessageEvent":{"type":"text_delta","delta":"x"}}'
    script.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"sys.stderr.write({stderr!r})\n"
        f"for line in {lines!r}:\n"
        f"    if line == {_PAD!r}:\n"
        f"        for _ in range({pad_lines}):\n"
        f"            sys.stdout.write({delta!r} + '\\n')\n"
        "        continue\n"
        "    sys.stdout.write(line + '\\n')\n"
        "    sys.stdout.flush()\n"
        f"sys.exit({rc})\n"
    )
    script.chmod(0o755)
    return script


async def _run_fake_pi(tmp_path: Path, script: Path) -> list:
    runner = PiRunner(extra_args=[], model=None, provider=None)
    runner.command = lambda: str(script)  # type: ignore[method-assign]
    resume = ResumeToken(engine=ENGINE, value="s1")
    with anyio.fail_after(10):
        return [evt async for evt in runner.run("hi", resume)]


@pytest.mark.anyio
async def test_run_completes_on_agent_settled_after_retry(tmp_path: Path) -> None:
    """Pi >= 0.80.5: agent_end{willRetry:true} must not end the run."""
    script = _fake_pi(tmp_path, _retry_stream(will_retry=True, settled=True))
    events = await _run_fake_pi(tmp_path, script)

    completed = [e for e in events if isinstance(e, CompletedEvent)]
    assert len(completed) == 1
    assert events[-1] is completed[0]
    assert completed[0].ok is True
    assert completed[0].answer == "Retried answer"
    assert completed[0].error is None
    titles = [e.action.title for e in events if isinstance(e, ActionEvent)]
    assert "retry succeeded" in titles


@pytest.mark.anyio
async def test_run_legacy_pi_without_agent_settled_completes_at_exit(
    tmp_path: Path,
) -> None:
    """Pi < 0.80.5 never sends agent_settled: the last agent_end wins at exit."""
    script = _fake_pi(tmp_path, _retry_stream(will_retry=True, settled=False))
    events = await _run_fake_pi(tmp_path, script)

    completed = [e for e in events if isinstance(e, CompletedEvent)]
    assert len(completed) == 1
    assert completed[0].ok is True
    assert completed[0].answer == "Retried answer"


@pytest.mark.anyio
@pytest.mark.parametrize("retry_in_progress", [False, True])
async def test_unsettled_process_failure_keeps_answer_and_reports_crash(
    tmp_path: Path, retry_in_progress: bool
) -> None:
    lines = _retry_stream(will_retry=True, settled=False)
    if retry_in_progress:
        # The retry starts but dies before producing an answer.
        lines = lines[: lines.index(_PAD)]
    script = _fake_pi(tmp_path, lines, rc=137, stderr="out of memory\n")
    events = await _run_fake_pi(tmp_path, script)

    assert isinstance(events[0], StartedEvent)
    assert [e for e in events if isinstance(e, CompletedEvent)] == [events[-1]]
    final = events[-1]
    assert final.ok is False
    assert final.answer == ("" if retry_in_progress else "Retried answer")
    assert "pi failed (rc=137)" in final.error
    assert "out of memory" in final.error
    assert "503 overloaded" not in final.error
    assert isinstance(events[-2], ActionEvent)
    assert events[-2].action.title == final.error


@pytest.mark.anyio
async def test_clean_exit_during_retry_reports_missing_agent_end(
    tmp_path: Path,
) -> None:
    lines = _retry_stream(will_retry=True, settled=False)
    events = await _run_fake_pi(
        tmp_path, _fake_pi(tmp_path, lines[: lines.index(_PAD)])
    )

    assert isinstance(events[-1], CompletedEvent)
    assert events[-1].ok is False
    assert "finished without an agent_end event" in events[-1].error


@pytest.mark.anyio
async def test_run_keeps_reading_past_first_agent_end(tmp_path: Path) -> None:
    """More than a pipe buffer of output after the first agent_end must not
    stall Pi (it blocks on a full stdout pipe if Untether stops reading)."""
    script = _fake_pi(
        tmp_path, _retry_stream(will_retry=True, settled=True), pad_lines=5000
    )
    events = await _run_fake_pi(tmp_path, script)

    completed = [e for e in events if isinstance(e, CompletedEvent)]
    assert len(completed) == 1
    assert completed[0].answer == "Retried answer"


@pytest.mark.anyio
async def test_run_exhausted_retry_still_reports_error(tmp_path: Path) -> None:
    script = _fake_pi(
        tmp_path,
        [
            '{"type":"session","version":3,"id":"s1","cwd":"/tmp"}',
            '{"type":"agent_start"}',
            f'{{"type":"message_end","message":{_ERR_ASSISTANT}}}',
            f'{{"type":"agent_end","messages":[{_ERR_ASSISTANT}],"willRetry":false}}',
            '{"type":"agent_settled","aborted":false}',
        ],
    )
    events = await _run_fake_pi(tmp_path, script)

    completed = [e for e in events if isinstance(e, CompletedEvent)]
    assert len(completed) == 1
    assert completed[0].ok is False
    assert completed[0].error == "503 overloaded"


@pytest.mark.anyio
@pytest.mark.parametrize("settled", [True, False])
async def test_907_agent_end_too_long_to_read_keeps_the_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settled: bool
) -> None:
    """agent_end repeats the whole run on one line, images included. The
    answer already came in its own message_end."""
    monkeypatch.setattr("untether.utils.streams._MAX_LINE_BYTES", 100_000)
    lines = _retry_stream(will_retry=True, settled=settled)
    image = "A" * 400_000
    turn_end = f'{{"type":"turn_end","message":{{}},"toolResults":["{image}"]}}'
    end = next(i for i in reversed(range(len(lines))) if "agent_end" in lines[i])
    lines[end] = lines[end].replace('"messages":[', f'"messages":["{image}",')
    lines.insert(end, turn_end)
    script = _fake_pi(tmp_path, lines)
    events = await _run_fake_pi(tmp_path, script)

    completed = [e for e in events if isinstance(e, CompletedEvent)]
    assert completed == [events[-1]]
    assert completed[0].ok is True
    assert completed[0].answer == "Retried answer"
    titles = [e.action.title for e in events if isinstance(e, ActionEvent)]
    assert not [t for t in titles if "too long" in t]


@pytest.mark.anyio
async def test_907_agent_end_too_long_after_a_failed_run_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("untether.utils.streams._MAX_LINE_BYTES", 100_000)
    script = _fake_pi(
        tmp_path,
        [
            '{"type":"session","version":3,"id":"s1","cwd":"/tmp"}',
            '{"type":"agent_start"}',
            f'{{"type":"tool_execution_end","toolCallId":"t","result":"{"A" * 400_000}"}}',
            f'{{"type":"message_end","message":{_ERR_ASSISTANT}}}',
            f'{{"type":"agent_end","messages":["{"A" * 400_000}"]}}',
            '{"type":"agent_settled","aborted":false}',
        ],
    )
    events = await _run_fake_pi(tmp_path, script)

    assert events[-1].ok is False
    assert events[-1].error == "503 overloaded"
    assert [e.action.title for e in events if isinstance(e, ActionEvent)] == [
        "Skipped an event from pi that was too long to read"
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("retried", [False, True])
@pytest.mark.parametrize("role_first", [True, False])
async def test_907_answer_too_long_to_read_is_not_reported_as_an_earlier_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retried: bool, role_first: bool
) -> None:
    """Only the latest assistant message counts, so when it was skipped the
    run can't finish well with the text of the one before."""
    monkeypatch.setattr("untether.utils.streams._MAX_LINE_BYTES", 100_000)
    long_text = "A" * 400_000
    fields = [
        '"role":"assistant"',
        f'"content":[{{"type":"text","text":"{long_text}"}}]',
    ]
    message = "{" + ",".join(fields if role_first else fields[::-1]) + "}"
    earlier = '{"role":"assistant","content":[{"type":"text","text":"Looking"}]}'
    script = _fake_pi(
        tmp_path,
        [
            '{"type":"session","version":3,"id":"s1","cwd":"/tmp"}',
            '{"type":"agent_start"}',
            f'{{"type":"message_end","message":{earlier}}}',
            f'{{"type":"message_end","message":{message}}}',
            *([f'{{"type":"message_end","message":{_OK_ASSISTANT}}}'] * retried),
            f'{{"type":"agent_end","messages":[{message}]}}',
            '{"type":"agent_settled","aborted":false}',
        ],
    )
    events = await _run_fake_pi(tmp_path, script)

    assert events[-1].ok is retried
    assert events[-1].error == (
        None if retried else "Pi's last message was too long to read"
    )


# ---------------------------------------------------------------------------
# #1385 — Pi 1.5.2 events Untether doesn't render must not warn
# ---------------------------------------------------------------------------

_ENTRY_APPENDED = (
    '{"type":"entry_appended","entry":{"type":"context_edit","id":"be84f578",'
    '"parentId":"56af16d8","targetId":"56af16d8","replacement":null}}'
)


@pytest.mark.anyio
async def test_retry_entry_appended_does_not_warn(tmp_path: Path) -> None:
    """Pi 1.5.2 sends entry_appended between auto_retry_start and the retried
    agent_start; a type from a newer Pi is skipped quietly too."""
    from structlog.testing import capture_logs

    lines = _retry_stream(will_retry=True, settled=True)
    lines.insert(lines.index('{"type":"agent_start"}', 2), _ENTRY_APPENDED)
    lines.insert(-1, '{"type":"brand_new_pi_event","x":1}')
    script = _fake_pi(tmp_path, lines)
    with capture_logs() as logs:
        events = await _run_fake_pi(tmp_path, script)

    completed = [e for e in events if isinstance(e, CompletedEvent)]
    assert len(completed) == 1
    assert completed[0].answer == "Retried answer"
    assert not [r for r in logs if r.get("event") == "jsonl.msgspec.invalid"]
    assert not [
        e for e in events if isinstance(e, ActionEvent) and "invalid" in e.action.title
    ]


def test_malformed_known_event_still_warns() -> None:
    from structlog.testing import capture_logs

    runner = PiRunner(extra_args=[], model=None, provider=None)
    line = '{"type":"tool_execution_start"}'  # toolCallId is required
    try:
        pi_schema.decode_event(line)
    except Exception as exc:  # noqa: BLE001
        error = exc
    with capture_logs() as logs:
        out = runner.decode_error_events(
            raw=line, line=line, error=error, state=runner.new_state("hi", None)
        )
    assert out == []
    warned = [r for r in logs if r.get("event") == "jsonl.msgspec.invalid"]
    assert len(warned) == 1 and warned[0]["log_level"] == "warning"


def test_unknown_event_type_helper() -> None:
    assert pi_schema.unknown_event_type('{"type":"brand_new"}') == "brand_new"
    assert pi_schema.unknown_event_type('{"type":"entry_appended"}') is None
    assert pi_schema.unknown_event_type("not json") is None
    assert pi_schema.unknown_event_type("[1]") is None
