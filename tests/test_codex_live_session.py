"""Codex app-server live sessions (#964, phase 964-3b).

The live-session backend (``live_sessions._CodexLive``) over the 3a turn
state machine: follow-ups as ``turn/start`` (or ``thread/compact/start``)
written only once the session is idle, the lifecycle (idle close after
``post_result_limbo_grace``, ``live_session_max_s`` deferred to the turn
boundary), close paths and their notices (never quarantined), the #1001
death notice, options / cwd changes, the handoff wait, the stuck
``pending_start`` bound, and the kill switches (``[watchdog] live_sessions =
false``, unattended runs, ``transport = "exec"``) keeping per-run behaviour.
All against the fake app-server in ``test_codex_app_server_runner``.
"""

from __future__ import annotations

import json
import os
import signal
from pathlib import Path
from typing import Any

import anyio
import pytest
from structlog.testing import capture_logs

from tests import test_codex_app_server_runner as _rt
from tests.test_codex_app_server_runner import THREAD, Fake
from tests.test_codex_app_server_turns import (
    RESUME,
    LiveRun,
    _completed_run,
    _live,
    _live_runner,
    _turn_done,
    _turns,
)
from untether.live_followup import inject_live_followup
from untether.live_sessions import live_backend
from untether.model import ActionEvent, CompletedEvent, ResumeToken, TurnEvent
from untether.runners import codex_app_server as gate
from untether.runners.codex_rpc import CodexRpcPeer, Response, RpcError
from untether.runners.run_options import EngineRunOptions, apply_run_options
from untether.scheduler import ThreadJob

project = _rt.project
gate_calls = _rt.gate_calls
_fresh_cache = _rt._fresh_cache

BACKEND = live_backend("codex")
CONTINUE_JOB = ThreadJob(
    chat_id=1,
    user_msg_id=2,
    text="again",
    resume_token=ResumeToken("codex", "", is_continue=True),
)


@pytest.fixture(autouse=True)
def _app_server_on(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(gate, "APP_SERVER_ACTIVE", True)
    gate._RUNS_BY_THREAD.clear()
    yield
    gate._RUNS_BY_THREAD.clear()


def _settings(monkeypatch: pytest.MonkeyPatch, grace: float, cap: float = 14400.0):
    monkeypatch.setattr(gate, "_live_settings", lambda: (True, grace, cap))


def _events(logs: list[dict], name: str) -> list[dict]:
    return [e for e in logs if e["event"] == name]


class Listener:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, kind: str, payload: dict[str, Any]) -> None:
        self.calls.append((kind, payload))


async def _run_until_idle(run: LiveRun, listener: Listener | None = None) -> None:
    await run.until(_completed_run)
    if listener is not None:
        assert BACKEND.add_listener(THREAD, listener)


# --- the backend's shape -------------------------------------------------------


@pytest.mark.anyio
async def test_backend_without_a_session() -> None:
    assert BACKEND.get(THREAD) is None
    assert BACKEND.is_accepting(THREAD) is False
    assert BACKEND.idle_count() == 0
    assert BACKEND.linger_info(THREAD) is None
    assert BACKEND.turn_pending(THREAD) is False
    assert BACKEND.live_bg_count(THREAD) == 0
    assert BACKEND.holds_background_jobs(THREAD) is False
    assert BACKEND.spawn_options(THREAD) is None
    assert BACKEND.spawn_cwd(THREAD) is None
    assert BACKEND.pre_inject_close_reason(THREAD) is None
    assert await BACKEND.close(THREAD, "cancel", notice=True) is False
    assert BACKEND.add_listener(THREAD, Listener()) is False
    assert await BACKEND.close_steer_window(THREAD, "cancel") is False
    assert await BACKEND.interrupt_pending_turn(THREAD, any_turn=True) is False
    assert await BACKEND.inject_when_idle(THREAD, "x", command_uuid="u") is False
    assert await BACKEND.steer(THREAD, "x", command_uuid="u") == "window_closed"
    assert await BACKEND.wait_for_handoff(THREAD, 1.0) == "free"
    assert await BACKEND.close_idle_for_continue(None) == 0


@pytest.mark.anyio
async def test_idle_session_reads_through_the_backend(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    fake = Fake(tmp_path)

    async def body(run: LiveRun) -> None:
        assert BACKEND.get(THREAD) is run.state
        assert BACKEND.is_accepting(THREAD) is True
        assert BACKEND.idle_count() == 1
        assert BACKEND.linger_info(THREAD) == (True, 0)
        assert BACKEND.turn_pending(THREAD) is False
        assert BACKEND.spawn_cwd(THREAD) == project
        assert BACKEND.spawn_options(THREAD) is None  # apply_run_options(None)

    await _live(fake, body)


# --- follow-ups -------------------------------------------------------------


@pytest.mark.anyio
async def test_followup_waits_for_turn_completed_then_turn_start(
    tmp_path: Path,
    project: Path,
    gate_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§7 exit gate: a follow-up queued while the first turn runs is written
    only once that turn completed, as a turn/start carrying only the thread,
    the text and its clientUserMessageId; its turn is a followup segment."""
    fake = Fake(tmp_path, complete_delay=0.6)
    seen: list[tuple[bool, int]] = []
    real = gate.start_followup

    async def spy(state: Any, text: str, **kw: Any) -> str:
        seen.append((state.turn_open, state.completed_turns))
        return await real(state, text, **kw)

    monkeypatch.setattr(gate, "start_followup", spy)
    run = LiveRun(_live_runner(fake))
    outcomes: list[bool] = []
    with apply_run_options(None), anyio.fail_after(30):
        async with anyio.create_task_group() as tg:
            tg.start_soon(run.consume)
            with anyio.fail_after(10):
                while THREAD not in gate._RUNS_BY_THREAD or not run.state.turn_open:
                    await anyio.sleep(0.01)
            assert BACKEND.turn_pending(THREAD) is True
            outcomes.append(
                await BACKEND.inject_when_idle(THREAD, "next", command_uuid="f1")
            )
            await run.until(_turn_done(2))
            await run.close()
    assert outcomes == [True]
    assert seen == [(False, 1)]  # never while turn 1 was open
    received = [m.get("method") for m in fake.received()]
    assert received.count("turn/start") == 2
    assert fake.requests("turn/start")[1] == {
        "threadId": THREAD,
        "input": [{"type": "text", "text": "next"}],
        "clientUserMessageId": "f1",
    }
    assert _turns(run.events) == [
        ("started", 2, "followup", "f1", None, None),
        ("completed", 2, "followup", "f1", True, "reply 2"),
    ]
    assert sum(isinstance(e, CompletedEvent) for e in run.events) == 1


@pytest.mark.anyio
async def test_inject_live_followup_logs_codex_injected(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    fake = Fake(tmp_path)
    job = ThreadJob(chat_id=1, user_msg_id=2, text="more", resume_token=RESUME)

    async def body(run: LiveRun) -> None:
        with capture_logs() as logs:
            assert await inject_live_followup(job) is True
        assert len(_events(logs, "codex.live_session.injected")) == 1
        await run.until(_turn_done(2))

    run = await _live(fake, body)
    assert _turns(run.events)[0][:3] == ("started", 2, "followup")


@pytest.mark.anyio
async def test_idle_steer_is_written_idle_followup(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    fake = Fake(tmp_path)
    outcomes: list[str] = []

    async def body(run: LiveRun) -> None:
        with capture_logs() as logs:
            outcomes.append(await BACKEND.steer(THREAD, "also", command_uuid="s1"))
        assert [e["mid_turn"] for e in _events(logs, "codex.live_session.steered")] == [
            False
        ]
        await run.until(_turn_done(2))

    run = await _live(fake, body)
    assert outcomes == ["written_idle"]
    assert _turns(run.events)[0] == ("started", 2, "followup", "s1", None, None)


@pytest.mark.anyio
async def test_compact_injected_into_live_session(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    fake = Fake(tmp_path)

    async def body(run: LiveRun) -> None:
        assert await BACKEND.inject_when_idle(THREAD, "/compact", command_uuid="c1")
        await run.until(_turn_done(2))

    run = await _live(fake, body)
    assert fake.requests("thread/compact/start") == [{"threadId": THREAD}]
    assert len(fake.requests("turn/start")) == 1
    done = [
        e for e in run.events if isinstance(e, TurnEvent) and e.phase == "completed"
    ]
    assert done[0].command_uuid == "c1" and done[0].ok is True
    assert done[0].usage["compaction"]["manual_success"] is True


@pytest.mark.anyio
async def test_refused_followup_closes_the_idle_session(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    """A refusal is returned once (the message takes the resume path) and
    the session closes, so the scheduler's retries never write it again."""
    fake = Fake(tmp_path, followup={"error": "thread is busy"})

    async def body(run: LiveRun) -> None:
        assert await BACKEND.inject_when_idle(THREAD, "x", command_uuid="f1") is False
        assert BACKEND.is_accepting(THREAD) is False
        with anyio.fail_after(10):
            await run.done.wait()

    await _live(fake, body)
    assert len(fake.requests("turn/start")) == 2


# --- the stuck pending_start (3a's flagged edge) ------------------------------


@pytest.mark.anyio
async def test_a_followup_whose_turn_never_starts_stops_counting_as_pending(
    tmp_path: Path,
    project: Path,
    gate_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Written, never answered, no turn: after ``FOLLOWUP_TURN_TIMEOUT_S`` it
    no longer holds the session busy, so the next follow-up isn't refused
    as busy forever and the idle close can run."""
    monkeypatch.setattr(gate, "FOLLOWUP_RESPONSE_S", 0.2)
    monkeypatch.setattr(gate, "FOLLOWUP_TURN_TIMEOUT_S", 0.5)
    _settings(monkeypatch, grace=0.3)
    fake = Fake(tmp_path, followup={"swallow": True})
    run = LiveRun(_live_runner(fake, live_poll_s=0.05))
    with apply_run_options(None), anyio.fail_after(30), capture_logs() as logs:
        async with anyio.create_task_group() as tg:
            tg.start_soon(run.consume)
            await _run_until_idle(run)
            state = run.state
            assert await gate.start_followup(state, "x", command_uuid="f1") == (
                "unconfirmed"
            )
            assert BACKEND.turn_pending(THREAD) is True
            assert await gate.start_followup(state, "y", command_uuid="f2") == "busy"
            with anyio.fail_after(10):
                await run.done.wait()  # expired, then idle-closed
    assert [
        e["command_uuid"]
        for e in _events(logs, "codex.live_session.followup_turn_timeout")
    ] == ["f1"]
    assert [e["reason"] for e in _events(logs, "codex.live_session.stdin_closed")] == [
        "idle_no_tasks"
    ]


def test_expire_stale_start_keeps_a_started_or_young_start() -> None:
    state = _rt._app_state(_rt._bare_runner())
    assert gate._expire_stale_start(state) is False
    wait = gate._StartWait(command_uuid="f", text="t")
    state.pending_start = wait
    assert gate._expire_stale_start(state) is True
    assert gate._expire_stale_start(state, wait.at + 1e6) is False
    assert state.pending_start is None and wait.done.is_set()
    started = gate._StartWait(command_uuid="g", text="t", started=True)
    state.pending_start = started
    assert gate._expire_stale_start(state, started.at + 1e6) is True


# --- lifecycle ----------------------------------------------------------------


@pytest.mark.anyio
async def test_idle_close_after_grace(
    tmp_path: Path,
    project: Path,
    gate_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _settings(monkeypatch, grace=0.3)
    fake = Fake(tmp_path)
    run = LiveRun(_live_runner(fake, live_poll_s=0.05))
    listener = Listener()
    with apply_run_options(None), anyio.fail_after(30), capture_logs() as logs:
        async with anyio.create_task_group() as tg:
            tg.start_soon(run.consume)
            await _run_until_idle(run, listener)
            with anyio.fail_after(10):
                await run.done.wait()
    assert [e["reason"] for e in _events(logs, "codex.live_session.stdin_closed")] == [
        "idle_no_tasks"
    ]
    assert listener.calls == [
        ("closed", {"reason": "idle_no_tasks", "quarantined": False, "tasks": []})
    ]
    assert gate._RUNS_BY_THREAD == {}


def _idle_state() -> Any:
    state = _rt._app_state(_rt._bare_runner())
    state.live_mode = True
    state.completed_turns = 1
    state.idle_grace_s = 0.0
    return state


@pytest.mark.anyio
async def test_pending_approval_pauses_idle_timer() -> None:
    runner = _rt._bare_runner()
    state = _idle_state()
    gate._RUNS_BY_THREAD[THREAD] = state
    state.waiting[THREAD] = ("waitingOnApproval",)
    for _ in range(3):
        assert await runner._live_tick(state) is False
    assert state.closing is False and state.idle_since is None
    state.waiting.clear()
    await runner._live_tick(state)  # starts the idle period
    await runner._live_tick(state)
    assert state.closing is True and state.live_close_reason == "idle_no_tasks"


@pytest.mark.anyio
async def test_tick_never_waits_for_a_followup_being_written() -> None:
    """The reader runs the tick and reads the follow-up's answer: it must
    not block on the lock the writer holds."""
    runner = _rt._bare_runner()
    state = _idle_state()
    gate._RUNS_BY_THREAD[THREAD] = state
    state.idle_since = 0.0
    async with state.lock:
        with anyio.fail_after(1):
            assert await runner._live_tick(state) is False
    assert state.closing is False


@pytest.mark.anyio
async def test_abs_cap_defers_to_turn_boundary() -> None:
    runner = _rt._bare_runner()
    runner.abs_cap_turn_grace_s = 1800.0
    state = _idle_state()
    state.idle_grace_s = 1e9
    state.live_max_s = 1.0
    state.spawned_at -= 5
    state.turn_open = True
    gate._RUNS_BY_THREAD[THREAD] = state
    listener = Listener()
    state.listeners.append(listener)
    with capture_logs() as logs:
        await runner._live_tick(state)
        await runner._live_tick(state)
    assert state.closing is False
    assert len(_events(logs, "codex.live_session.abs_cap_deferred")) == 1
    # The turn ends: closed at the boundary, no notice (nothing was cut).
    state.turn_open = False
    await runner._live_tick(state)
    assert state.live_close_reason == "abs_cap" and listener.calls == []


@pytest.mark.anyio
async def test_abs_cap_closes_mid_turn_after_its_grace_with_a_notice() -> None:
    runner = _rt._bare_runner()
    runner.abs_cap_turn_grace_s = 0.0
    state = _idle_state()
    state.live_max_s = 1.0
    state.spawned_at -= 5
    state.turn_open = True
    gate._RUNS_BY_THREAD[THREAD] = state
    listener = Listener()
    state.listeners.append(listener)
    await runner._live_tick(state)
    assert listener.calls == [
        ("closing", {"reason": "abs_cap", "tasks": [], "mid_turn": True, "max_s": 1.0})
    ]


@pytest.mark.anyio
async def test_a_close_the_process_ignores_ends_the_read_loop() -> None:
    runner = _rt._bare_runner()
    runner.exit_grace_s = 0.0
    state = _idle_state()
    state.closing = True
    state.closed_at = 0.0
    assert await runner._live_tick(state) is True


# --- close paths -----------------------------------------------------------------


@pytest.mark.anyio
async def test_cancel_idle_closes(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    fake = Fake(tmp_path)
    listener = Listener()
    run = LiveRun(_live_runner(fake))
    with apply_run_options(None), anyio.fail_after(30), capture_logs() as logs:
        async with anyio.create_task_group() as tg:
            tg.start_soon(run.consume)
            await _run_until_idle(run, listener)
            assert await BACKEND.close(THREAD, "cancel", notice=True) is True
            assert await BACKEND.close(THREAD, "cancel", notice=True) is False
            with anyio.fail_after(10):
                await run.done.wait()
    assert [e["reason"] for e in _events(logs, "codex.live_session.stdin_closed")] == [
        "cancel"
    ]
    assert listener.calls == [
        ("closing", {"reason": "cancel", "tasks": []}),
        ("closed", {"reason": "cancel", "quarantined": False, "tasks": []}),
    ]
    assert gate._RUNS_BY_THREAD == {}


@pytest.mark.anyio
async def test_close_never_quarantines_and_only_if_idle_refuses_mid_turn(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    fake = Fake(tmp_path, followup={"hold": True})

    async def body(run: LiveRun) -> None:
        assert await gate.start_followup(run.state, "x", command_uuid="f1") == "started"
        await run.until(lambda e: isinstance(e, TurnEvent) and e.phase == "started")
        assert (
            await BACKEND.close(THREAD, "options_changed", only_if_idle=True) is False
        )
        assert BACKEND.is_accepting(THREAD) is True

    await _live(fake, body)


@pytest.mark.anyio
async def test_cancel_mid_turn_interrupts_then_closes(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    """D4: the bridge interrupts the open turn natively, then closes."""
    fake = Fake(tmp_path, followup={"hold": True})

    async def body(run: LiveRun) -> None:
        await gate.start_followup(run.state, "x", command_uuid="f1")
        await run.until(lambda e: isinstance(e, TurnEvent) and e.phase == "started")
        # Nothing pending and no time limit: the caller's stop path runs.
        assert await BACKEND.interrupt_pending_turn(THREAD) is False
        assert await BACKEND.close_steer_window(THREAD, "cancel") is True
        assert BACKEND.get(THREAD).steer_closed is True
        assert await BACKEND.steer(THREAD, "late", command_uuid="s") == "window_closed"
        assert await BACKEND.interrupt_pending_turn(THREAD, any_turn=True) is True
        assert BACKEND.idle_count() == 1
        assert await BACKEND.close(THREAD, "cancel", notice=True) is True

    run = await _live(fake, body)
    assert fake.requests("turn/interrupt") == [{"threadId": THREAD, "turnId": "turn-2"}]
    done = [
        e for e in run.events if isinstance(e, TurnEvent) and e.phase == "completed"
    ]
    assert [(e.turn, e.ok) for e in done] == [(2, False)]
    assert sum(isinstance(e, CompletedEvent) for e in run.events) == 1


@pytest.mark.anyio
async def test_cancel_with_a_card_open_reads_cancelled_not_withdrawn(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    """#1689: /cancel or /new interrupts the turn waiting on a card; Codex
    then clears it, but the row says the user cancelled, not Codex."""
    request = {
        "id": 71,
        "method": "item/commandExecution/requestApproval",
        "params": {"threadId": THREAD, "itemId": "c9", "command": "rm -rf build"},
    }
    fake = Fake(tmp_path, followup={"approval": request, "hold": True})

    async def body(run: LiveRun) -> None:
        await gate.start_followup(run.state, "x", command_uuid="f1")
        with anyio.fail_after(5):
            while not run.state.cards.pending:
                await anyio.sleep(0.01)
        # Codex's thread/status/changed flag (the fake doesn't send it).
        run.state.waiting[THREAD] = ("waitingOnApproval",)
        assert await BACKEND.interrupt_pending_turn(THREAD) is True
        assert await BACKEND.close(THREAD, "cancel", notice=True) is True

    run = await _live(fake, body)
    [closed] = [
        e
        for e in run.events
        if isinstance(e, ActionEvent)
        and e.phase == "completed"
        and (e.action.detail or {}).get("request_id")
    ]
    assert closed.action.title.startswith("⏹️ Cancelled: ")
    assert "Withdrawn" not in closed.action.title
    assert closed.ok is False


@pytest.mark.anyio
async def test_options_change_closes_and_resumes(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    fake = Fake(tmp_path)
    job = ThreadJob(chat_id=1, user_msg_id=2, text="more", resume_token=RESUME)
    other = EngineRunOptions(model="gpt-other")

    async def options_for(_job: ThreadJob) -> Any:
        return other

    async def body(run: LiveRun) -> None:
        # Steer while idle: refused, the queue path decides.
        assert (
            await BACKEND.steer(THREAD, "x", command_uuid="s", run_options=other)
            == "options_changed"
        )
        with capture_logs() as logs:
            assert await inject_live_followup(job, options_for=options_for) is False
        assert len(_events(logs, "codex.live_session.options_changed")) == 1
        with anyio.fail_after(10):
            await run.done.wait()

    await _live(fake, body)
    assert len(fake.requests("turn/start")) == 1  # nothing written into it
    assert gate._RUNS_BY_THREAD == {}  # the resume finds the thread free
    assert await BACKEND.wait_for_handoff(THREAD, 1.0) == "free"


@pytest.mark.anyio
async def test_cwd_change_closes(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    fake = Fake(tmp_path)
    job = ThreadJob(chat_id=1, user_msg_id=2, text="more", resume_token=RESUME)

    async def cwd_for(_job: ThreadJob) -> Path:
        return tmp_path

    async def body(run: LiveRun) -> None:
        assert (
            await BACKEND.steer(THREAD, "x", command_uuid="s", cwd=tmp_path)
            == "options_changed"
        )
        assert await inject_live_followup(job, cwd_for=cwd_for) is False
        with anyio.fail_after(10):
            await run.done.wait()

    await _live(fake, body)
    assert len(fake.requests("turn/start")) == 1


@pytest.mark.anyio
async def test_handoff_waits_for_old_process(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    fake = Fake(tmp_path)
    outcomes: list[str] = []

    async def body(run: LiveRun) -> None:
        outcomes.append(await BACKEND.wait_for_handoff(THREAD, 0.3))
        await gate.close_live_session(THREAD, "options_changed")
        outcomes.append(await BACKEND.wait_for_handoff(THREAD, 10))

    await _live(fake, body)
    assert outcomes == ["timed_out", "exited"]


@pytest.mark.anyio
async def test_close_idle_for_continue_closes_sessions_in_that_cwd(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    fake = Fake(tmp_path)

    async def body(run: LiveRun) -> None:
        assert await BACKEND.close_idle_for_continue(tmp_path) == 0
        assert await BACKEND.close_idle_for_continue(project) == 1
        assert run.state.live_close_reason == "continue"

    await _live(fake, body)


@pytest.mark.anyio
@pytest.mark.parametrize("already_closing", [False, True])
async def test_1733_continue_waits_for_the_closed_process_to_exit(
    tmp_path: Path, project: Path, gate_calls: list[str], already_closing: bool
) -> None:
    """Codex refuses a thread whose old process is still exiting ("already
    has an active writer"). ``already_closing``: a second ``/continue``, or
    one just after the idle close or a ``/cancel``."""
    fake = Fake(tmp_path)

    async def cwd_for(_job: ThreadJob) -> Path:
        return project

    async def body(run: LiveRun) -> None:
        if already_closing:
            await gate.close_live_session(THREAD, "cancel")
            assert BACKEND.idle_count() == 0
        assert THREAD in gate._RUNS_BY_THREAD
        assert await inject_live_followup(CONTINUE_JOB, cwd_for=cwd_for) is False
        assert THREAD not in gate._RUNS_BY_THREAD

    await _live(fake, body)


@pytest.mark.anyio
async def test_1733_a_run_being_cancelled_counts_as_closing(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    """The bridge refuses steers first, then interrupts the turn (up to 3 s)."""
    fake = Fake(tmp_path)

    async def body(run: LiveRun) -> None:
        assert not BACKEND.closing_cwds()
        assert BACKEND.is_accepting(THREAD)
        await BACKEND.close_steer_window(THREAD, "cancel")
        assert not BACKEND.is_accepting(THREAD)
        assert BACKEND.closing_cwds() == {project}
        # #1765: nor is a queued message written into it: it resumes later.
        assert not await BACKEND.inject_when_idle(THREAD, "x", command_uuid="u")
        await gate.close_live_session(THREAD, "cancel")

    await _live(fake, body)


# --- death notice ------------------------------------------------------------------


@pytest.mark.anyio
async def test_unexpected_exit_while_idle_emits_died(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    fake = Fake(tmp_path)
    listener = Listener()
    run = LiveRun(_live_runner(fake))
    with apply_run_options(None), anyio.fail_after(30), capture_logs() as logs:
        async with anyio.create_task_group() as tg:
            tg.start_soon(run.consume)
            await _run_until_idle(run, listener)
            state = run.state
            os.kill(state.proc.pid, signal.SIGTERM)
            with anyio.fail_after(10):
                await run.done.wait()
    assert state.live_exit_cause == "external_signal"
    [(kind, payload)] = listener.calls
    assert kind == "died"
    assert payload["signal_name"] == "SIGTERM" and payload["quarantined"] is False
    assert payload["tasks"] == []
    assert len(_events(logs, "codex.live_session.died_unexpectedly")) == 1


# --- kill switches: per-run behaviour unchanged ------------------------------


async def _per_run(fake: Fake, options: EngineRunOptions | None = None) -> list[Any]:
    runner = _live_runner(fake)
    with apply_run_options(options), anyio.fail_after(20):
        return [evt async for evt in runner.run("hello", RESUME)]


@pytest.mark.anyio
async def test_live_sessions_off_keeps_per_run_close(
    tmp_path: Path,
    project: Path,
    gate_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``[watchdog] live_sessions = false`` (read from the settings)."""
    config = tmp_path / "untether.toml"
    config.write_text(
        '[transports.telegram]\nbot_token = "tok"\nchat_id = 123\n'
        "allow_any_user = true\n\n[watchdog]\nlive_sessions = false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("UNTETHER_CONFIG_PATH", str(config))
    assert gate._live_settings()[0] is False
    events = await _per_run(Fake(tmp_path))
    assert isinstance(events[-1], CompletedEvent) and events[-1].ok
    assert gate._RUNS_BY_THREAD == {}


@pytest.mark.anyio
async def test_unattended_run_not_kept_live(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    events = await _per_run(
        Fake(tmp_path), EngineRunOptions(unattended_trigger="cron:nightly")
    )
    assert isinstance(events[-1], CompletedEvent) and events[-1].ok
    assert gate._RUNS_BY_THREAD == {}


def test_exec_transport_has_no_live_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untether.live_sessions import supports_live_session
    from untether.runners.codex import CodexRunner, build_runner

    runner = build_runner({}, tmp_path)
    assert isinstance(runner, CodexRunner)
    assert not isinstance(runner, gate.CodexAppServerRunner)
    assert supports_live_session("codex") is False
    assert BACKEND.supports_steer is False


@pytest.mark.anyio
async def test_a_live_run_that_fails_before_any_turn_ends(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    """No turn ran (a refused thread/resume): nothing to keep live."""
    events = await _per_run(Fake(tmp_path, resume_error=True))
    assert isinstance(events[-1], CompletedEvent) and not events[-1].ok
    assert gate._RUNS_BY_THREAD == {}


# --- adversarial review of 3b ------------------------------------------------

_ASK = EngineRunOptions(permission_mode="ask")


async def _live_ask(fake: Fake, body: Any, **attrs: Any) -> LiveRun:
    run = LiveRun(_live_runner(fake, **attrs))
    with apply_run_options(_ASK), anyio.fail_after(30):
        async with anyio.create_task_group() as tg:
            tg.start_soon(run.consume)
            await run.until(_completed_run)
            await body(run)
            await run.close()
    return run


@pytest.mark.anyio
async def test_trust_removed_while_idle_closes_and_resumes_read_only(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    """§16 item 6: the trust Codex applies is re-read (config/read) before a
    follow-up; on drift the session closes (``trust_changed``) and the
    message resumes through a fresh spawn, which decides read-only."""
    cfg = tmp_path / "codex-config.json"
    trusted = {"projects": {str(project): {"trust_level": "trusted"}}}
    cfg.write_text(json.dumps(trusted))
    fake = Fake(tmp_path, config_file=str(cfg))
    outcomes: list[bool] = []

    async def body(run: LiveRun) -> None:
        cfg.write_text(json.dumps({"projects": {}}))  # trust removed
        with capture_logs() as logs:
            outcomes.append(
                await BACKEND.inject_when_idle(THREAD, "x", command_uuid="f1")
            )
            with anyio.fail_after(10):
                await run.done.wait()
        changed = _events(logs, "codex.live_session.trust_changed")
        assert [e["reason"] for e in changed] == ["drift"]
        closed = _events(logs, "codex.live_session.stdin_closed")
        assert [e["reason"] for e in closed] == ["trust_changed"]

    await _live_ask(fake, body)
    assert outcomes == [False]
    assert len(fake.requests("turn/start")) == 1  # never written into it
    assert fake.requests("thread/resume")[0]["sandbox"] == "workspace-write"
    with apply_run_options(_ASK), anyio.fail_after(20):
        [e async for e in _rt._runner(fake).run("x", RESUME)]
    assert fake.requests("thread/resume")[1]["sandbox"] == "read-only"


@pytest.mark.anyio
async def test_unverifiable_trust_fails_closed(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    trusted = {"projects": {str(project): {"trust_level": "trusted"}}}
    flag = tmp_path / "config-broken"
    fake = Fake(tmp_path, config=trusted, config_error_file=str(flag))
    outcomes: list[Any] = []

    async def body(run: LiveRun) -> None:
        flag.write_text("x")
        with capture_logs() as logs:
            outcomes.append(await BACKEND.steer(THREAD, "y", command_uuid="s1"))
            with anyio.fail_after(10):
                await run.done.wait()
        changed = _events(logs, "codex.live_session.trust_changed")
        assert [e["reason"] for e in changed] == ["unverifiable"]

    await _live_ask(fake, body)
    assert outcomes == ["options_changed"]
    assert len(fake.requests("turn/start")) == 1


@pytest.mark.anyio
async def test_unchanged_trust_still_takes_the_followup(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    trusted = {"projects": {str(project): {"trust_level": "trusted"}}}
    fake = Fake(tmp_path, config=trusted)

    async def body(run: LiveRun) -> None:
        assert await BACKEND.inject_when_idle(THREAD, "x", command_uuid="f1")
        await run.until(_turn_done(2))

    await _live_ask(fake, body)
    assert len(fake.requests("config/read")) == 2  # spawn + the follow-up


@pytest.mark.anyio
async def test_lifecycle_runs_under_steady_stdout(
    tmp_path: Path,
    project: Path,
    gate_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Frames faster than ``live_poll_s`` never starve the lifecycle: the
    idle close happens, and a process that ignores it (busy writing, never
    reading stdin) is escalated after the exit grace."""
    _settings(monkeypatch, grace=0.3)
    fake = Fake(tmp_path, chatter=30)
    run = LiveRun(_live_runner(fake, live_poll_s=0.2, exit_grace_s=0.3))
    with apply_run_options(None), anyio.fail_after(30), capture_logs() as logs:
        async with anyio.create_task_group() as tg:
            tg.start_soon(run.consume)
            await run.until(_completed_run)
            with anyio.fail_after(8):
                await run.done.wait()
    closed = _events(logs, "codex.live_session.stdin_closed")
    assert [e["reason"] for e in closed] == ["idle_no_tasks"]


def _expired_followup_state() -> tuple[Any, Any]:
    runner = _rt._bare_runner()
    state = _rt._app_state(runner)
    state.live_mode = True
    state.completed_turns = 2
    wait = gate._StartWait(command_uuid="old", text="t")
    wait.rid = 9
    state.pending_start = wait
    state.followup_rids.add(9)
    assert gate._expire_stale_start(state, wait.at + 1e6) is False
    state.turn_open, state.turn_id = True, "turn-new"  # a newer turn runs
    return runner, state


@pytest.mark.parametrize(
    "answer",
    [
        {"result": {"turn": {"id": "turn-old"}}},
        {"error": RpcError(code=-32600, message="late refusal")},
    ],
)
def test_late_answer_of_an_expired_followup_is_ignored(answer: dict) -> None:
    runner, state = _expired_followup_state()
    state.inbound = Response(9, "turn/start", **answer)
    with capture_logs() as logs:
        events = runner.translate(b"", state=state, resume=None, found_session=None)
    assert state.turn_id == "turn-new"  # /cancel still targets the current turn
    assert not any(isinstance(e, CompletedEvent) for e in events)
    assert len(_events(logs, "codex.app_server.followup_late_answer")) == 1


@pytest.mark.anyio
async def test_a_steer_blocked_behind_the_writer_never_writes_after_close() -> None:
    """#775 for Codex: close_steer_window (the /cancel path) returns only
    once no steer can still be written; one queued behind the writer is
    refused (``window_closed``, so the caller queues it)."""
    sent: list[bytes] = []
    release = anyio.Event()

    async def send(data: bytes) -> None:
        if not release.is_set():
            await release.wait()
        sent.append(data)

    state = _rt._app_state(_rt._bare_runner())
    state.live_mode = True
    state.completed_turns = 1
    state.turn_open, state.turn_id = True, "turn-2"
    state.peer = CodexRpcPeer(send)
    gate._RUNS_BY_THREAD[THREAD] = state
    results: list[Any] = []
    closed = anyio.Event()

    async def steer() -> None:
        results.append(await BACKEND.steer(THREAD, "late", command_uuid="u1"))

    async def close() -> None:
        await BACKEND.close_steer_window(THREAD, "cancel")
        closed.set()

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(state.peer.notify, "busy", {})  # holds the writer
            await anyio.sleep(0.05)
            tg.start_soon(steer)
            await anyio.sleep(0.05)
            tg.start_soon(close)
            await anyio.sleep(0.05)
            release.set()
            await closed.wait()
    assert results == ["window_closed"]
    assert not any(b"turn/steer" in line for line in sent)


# --- #1433 / #1431: checks re-run just before the write ---------------------


@pytest.mark.anyio
async def test_1433_options_changed_while_waiting_close_instead_of_writing(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    """Approval policy → Ask me while a follow-up waits for the turn: it must
    not be written into the old process; the idle session closes and the
    message resumes with the new options."""
    fake = Fake(tmp_path, complete_delay=0.6)
    job = ThreadJob(chat_id=1, user_msg_id=2, text="more", resume_token=RESUME)
    wanted: list[Any] = [None]  # spawned under apply_run_options(None)

    async def options_for(_job: ThreadJob) -> Any:
        return wanted[0]

    run = LiveRun(_live_runner(fake))
    outcomes: list[bool] = []

    async def queue() -> None:
        outcomes.append(await inject_live_followup(job, options_for=options_for))

    with capture_logs() as logs, apply_run_options(None), anyio.fail_after(30):
        async with anyio.create_task_group() as tg:
            tg.start_soon(run.consume)
            with anyio.fail_after(10):
                while THREAD not in gate._RUNS_BY_THREAD or not run.state.turn_open:
                    await anyio.sleep(0.01)
            tg.start_soon(queue)
            await anyio.sleep(0.1)
            wanted[0] = EngineRunOptions(permission_mode="untrusted")
            with anyio.fail_after(10):
                await run.done.wait()
    assert outcomes == [False]
    assert len(fake.requests("turn/start")) == 1  # nothing written into it
    closed = _events(logs, "codex.live_session.stdin_closed")
    assert [e["reason"] for e in closed] == ["options_changed"]


@pytest.mark.anyio
async def test_1431_transport_switch_to_exec_closes_the_idle_session(
    tmp_path: Path,
    project: Path,
    gate_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hot reload to ``transport = "exec"`` closes the idle app-server
    session at once, instead of the next message waiting ~60 s for the idle
    grace (found in the rc6 attestation, CX-3)."""
    fake = Fake(tmp_path)
    job = ThreadJob(chat_id=1, user_msg_id=2, text="TWO", resume_token=RESUME)

    async def body(run: LiveRun) -> None:
        monkeypatch.setattr(gate, "APP_SERVER_ACTIVE", False)
        assert BACKEND.enabled() is True  # the session is still reachable
        assert BACKEND.pre_inject_close_reason(THREAD) == "options_changed"
        assert await inject_live_followup(job) is False
        with anyio.fail_after(5):
            await run.done.wait()
        assert BACKEND.enabled() is False  # nothing live left

    await _live(fake, body)
    assert len(fake.requests("turn/start")) == 1


@pytest.mark.anyio
async def test_1425_followup_turn_carries_its_lead_time(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    """#815 parity: a follow-up written as the previous turn ended can have
    run (or finished) before Untether reads its ``turn/started`` — the reader
    is paused while the bridge delivers the previous final. The TurnEvent says
    how long ago the follow-up was written, so the footer isn't ``0s``."""
    fake = Fake(tmp_path, followup={"start_delay": 0.6})
    job = ThreadJob(chat_id=1, user_msg_id=2, text="more", resume_token=RESUME)

    async def body(run: LiveRun) -> None:
        assert await inject_live_followup(job) is True
        await run.until(_turn_done(2))

    run = await _live(fake, body)
    turns = [e for e in run.events if isinstance(e, TurnEvent)]
    start, end = turns[0], turns[-1]
    assert start.phase == "started" and start.reason == "followup"
    assert start.started_ago_s is not None and start.started_ago_s >= 0.5
    assert end.started_ago_s is None


# --- #1447: the bridge holds the reader while it delivers a final -----------


class _HoldingRun(LiveRun):
    """The bridge's early-final delivery (``on_completed`` /
    ``on_delivered``, up to 60 s each) runs inside its pull loop, so the
    reader is parked at its ``yield`` and reads nothing meanwhile."""

    def __init__(self, runner: Any, hold_s: float) -> None:
        super().__init__(runner)
        self.hold_s = hold_s
        self.released = anyio.Event()

    async def consume(self) -> None:
        try:
            with self.scope:
                agen = self.runner.run("hello", RESUME)
                try:
                    async for evt in agen:
                        self.events.append(evt)
                        if isinstance(evt, CompletedEvent):
                            await anyio.sleep(self.hold_s)
                            self.released.set()
                finally:
                    with anyio.CancelScope(shield=True):
                        await agen.aclose()
        finally:
            self.done.set()


async def _held_ask(fake: Fake, body: Any, hold_s: float) -> _HoldingRun:
    run = _HoldingRun(_live_runner(fake), hold_s)
    with apply_run_options(_ASK), anyio.fail_after(30):
        async with anyio.create_task_group() as tg:
            tg.start_soon(run.consume)
            await run.until(_completed_run)
            await body(run)
            await run.close()
    return run


@pytest.mark.anyio
async def test_1447_followup_waits_for_the_reader_during_final_delivery(
    tmp_path: Path,
    project: Path,
    gate_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A follow-up sent while the previous final is still being delivered
    (longer than the 5 s answer bound) waits for the reader, instead of
    failing its trust re-read as ``unverifiable`` and respawning."""
    monkeypatch.setattr(gate, "FOLLOWUP_RESPONSE_S", 0.3)
    trusted = {"projects": {str(project): {"trust_level": "trusted"}}}
    fake = Fake(tmp_path, config=trusted)

    async def body(run: LiveRun) -> None:
        with capture_logs() as logs:
            assert await BACKEND.inject_when_idle(THREAD, "x", command_uuid="f1")
            await run.until(_turn_done(2))
        assert _events(logs, "codex.live_session.trust_changed") == []
        assert _events(logs, "codex.live_session.stdin_closed") == []

    await _held_ask(fake, body, hold_s=1.0)
    assert len(fake.requests("turn/start")) == 2


@pytest.mark.anyio
async def test_1447_idle_steer_during_final_delivery_goes_to_the_queue(
    tmp_path: Path,
    project: Path,
    gate_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Steer mode: while the reader is held, an idle steer isn't written (its
    answer couldn't be read); ``result_pending`` hands it to the queue path,
    which waits, and the session stays live."""
    monkeypatch.setattr(gate, "FOLLOWUP_RESPONSE_S", 0.3)
    trusted = {"projects": {str(project): {"trust_level": "trusted"}}}
    fake = Fake(tmp_path, config=trusted)

    async def body(run: _HoldingRun) -> None:
        with capture_logs() as logs:
            assert await BACKEND.steer(THREAD, "y", command_uuid="s1") == (
                "result_pending"
            )
            assert await BACKEND.inject_when_idle(THREAD, "y", command_uuid="s1")
            await run.until(_turn_done(2))
        assert run.released.is_set()
        assert _events(logs, "codex.live_session.trust_changed") == []
        assert _events(logs, "codex.live_session.stdin_closed") == []

    await _held_ask(fake, body, hold_s=1.0)
    assert len(fake.requests("turn/start")) == 2


# --- #1450: a hot-reloaded extra_args respawns the live session --------------


@pytest.mark.anyio
async def test_1450_extra_args_changed_closes_the_idle_session(
    tmp_path: Path,
    project: Path,
    gate_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``[engines.codex] extra_args`` changed since spawn (a hot reload): the
    follow-up isn't written into the process started with the old argv; the
    idle session closes (``options_changed``) and the message resumes."""
    fake = Fake(tmp_path)
    job = ThreadJob(chat_id=1, user_msg_id=2, text="TWO", resume_token=RESUME)

    async def body(run: LiveRun) -> None:
        assert run.state.extra_args == ()
        monkeypatch.setattr(gate, "SPAWN_EXTRA_ARGS", ("-c", "notify=[]"))
        assert BACKEND.pre_inject_close_reason(THREAD) == "options_changed"
        with capture_logs() as logs:
            assert await inject_live_followup(job) is False
            with anyio.fail_after(5):
                await run.done.wait()
        closed = _events(logs, "codex.live_session.stdin_closed")
        assert [e["reason"] for e in closed] == ["options_changed"]

    await _live(fake, body)
    assert len(fake.requests("turn/start")) == 1


@pytest.mark.anyio
async def test_1450_extra_args_changed_while_waiting_closes_under_the_lock(
    tmp_path: Path,
    project: Path,
    gate_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reload lands after the pre-inject check: the check under the lock,
    just before the write, still refuses it."""
    fake = Fake(tmp_path)

    async def body(run: LiveRun) -> None:
        monkeypatch.setattr(gate, "SPAWN_EXTRA_ARGS", ("-c", "notify=[]"))
        assert await BACKEND.inject_when_idle(THREAD, "x", command_uuid="f1") is False
        with anyio.fail_after(5):
            await run.done.wait()

    await _live(fake, body)
    assert len(fake.requests("turn/start")) == 1


@pytest.mark.anyio
async def test_1450_unchanged_extra_args_reuse_the_session(
    tmp_path: Path,
    project: Path,
    gate_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Fake(tmp_path)
    job = ThreadJob(chat_id=1, user_msg_id=2, text="TWO", resume_token=RESUME)

    async def body(run: LiveRun) -> None:
        monkeypatch.setattr(gate, "SPAWN_EXTRA_ARGS", ())
        assert BACKEND.pre_inject_close_reason(THREAD) is None
        assert await inject_live_followup(job) is True
        await run.until(_turn_done(2))

    await _live(fake, body)
    assert len(fake.requests("turn/start")) == 2


@pytest.mark.anyio
async def test_1450_idle_steer_with_changed_extra_args_is_options_changed(
    tmp_path: Path,
    project: Path,
    gate_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Fake(tmp_path)

    async def body(run: LiveRun) -> None:
        monkeypatch.setattr(gate, "SPAWN_EXTRA_ARGS", ("-c", "notify=[]"))
        assert await BACKEND.steer(THREAD, "y", command_uuid="s1") == (
            "options_changed"
        )

    await _live(fake, body)
    assert len(fake.requests("turn/start")) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("answered", [True, False], ids=["slow answer", "no answer"])
async def test_1867_the_cards_cancel_button_works_while_the_turn_is_starting(
    tmp_path: Path, project: Path, gate_calls: list[str], answered: bool
) -> None:
    """Codex gets a follow-up only once the answer before it is out (#1447), so
    what is left is the wait for its reply."""
    from tests.test_live_session_bridge import tap_in_the_gap

    followup = {"start_delay": 1.0, "hold": True} if answered else {"swallow": True}
    fake = Fake(tmp_path, messages=[["ANSWER A", "final_answer"]], followup=followup)
    await tap_in_the_gap(_live_runner(fake), RESUME, "ANSWER A", gap="sent")
    assert len(fake.requests("turn/start")) == 2


@pytest.mark.anyio
async def test_1867_the_cards_cancel_button_works_once_codex_has_opened_the_turn(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    from tests.test_live_session_bridge import AheadOfTheBridge, tap_in_the_gap

    fake = Fake(
        tmp_path, messages=[["ANSWER A", "final_answer"]], followup={"hold": True}
    )
    await tap_in_the_gap(
        AheadOfTheBridge(_live_runner(fake)),
        RESUME,
        "ANSWER A",
        reported="codex.app_server.turn_started",
    )
    assert len(fake.requests("turn/start")) == 2


@pytest.mark.anyio
async def test_1867_a_second_tap_leaves_the_running_turn_alone(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    from tests.test_live_session_bridge import double_tap_while_running

    fake = Fake(tmp_path, messages=[["ANSWER A", "final_answer"]], complete_delay=1.5)
    await double_tap_while_running(_live_runner(fake), RESUME, "ANSWER A")
    assert len(fake.requests("turn/start")) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("cancelled", [True, False])
async def test_1867_a_busy_codex_leaves_the_message_cancellable(
    tmp_path: Path,
    project: Path,
    gate_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
    cancelled: bool,
) -> None:
    """Codex began a turn of its own between the check and the write: nothing
    was written, so the message waits on, and its card can still drop it."""
    from untether.scheduler import InjectCancel

    real, tries = gate.start_followup, []

    async def busy_first(state: Any, text: str, **kw: Any) -> str:
        assert token.claimed
        tries.append(text)
        return "busy" if len(tries) == 1 else await real(state, text, **kw)

    monkeypatch.setattr(gate, "start_followup", busy_first)
    fake, token = Fake(tmp_path), InjectCancel()

    async def body(run: LiveRun) -> None:
        outcome: list[bool] = []

        async def inject() -> None:
            outcome.append(
                await BACKEND.inject_when_idle(
                    THREAD, "next", command_uuid="f1", cancel=token
                )
            )

        async with anyio.create_task_group() as tg:
            tg.start_soon(inject)
            while not tries:
                await anyio.sleep(0.01)
            assert not token.claimed
            token.cancelled = cancelled
        assert outcome == [not cancelled]
        assert len(tries) == (1 if cancelled else 2)
        if not cancelled:
            await run.until(_turn_done(2))

    await _live(fake, body)
