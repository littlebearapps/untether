"""#776 phase 06: follow-ups go into a live Claude session (queue semantics)."""

from __future__ import annotations

import functools
import json
import os
import time
from pathlib import Path
from typing import Any

import anyio
import pytest
from structlog.testing import capture_logs

from tests.test_live_session_harness import _drive, _watchdog
from untether import runner_bridge as rb
from untether.live_followup import inject_live_followup
from untether.model import TURN_COMPLETE_MARKER, ResumeToken
from untether.runners import claude as claude_mod
from untether.runners.claude import (
    ClaudeStreamState,
    LiveSession,
    inject_when_idle,
)
from untether.scheduler import ThreadJob, ThreadScheduler
from untether.transport import MessageRef

pytestmark = pytest.mark.anyio

SID = "fake-live-session"


def _job(sid: str = SID, *, engine: str = "claude", text: str = "again") -> ThreadJob:
    return ThreadJob(
        chat_id=123,
        user_msg_id=20,
        text=text,
        resume_token=ResumeToken(engine=engine, value=sid),
        progress_ref=MessageRef(channel_id=123, message_id=99),
    )


# ── scheduler hook ──────────────────────────────────────────────────────────


async def test_scheduler_skips_resume_when_injected() -> None:
    ran: list[ThreadJob] = []

    async def run_job(job: ThreadJob) -> None:
        ran.append(job)

    async def inject(job: ThreadJob, **_: Any) -> bool:
        return True

    async with anyio.create_task_group() as tg:
        sched = ThreadScheduler(task_group=tg, run_job=run_job, inject_job=inject)
        busy = anyio.Event()  # never set: a live owner
        await sched.note_thread_known(_job().resume_token, busy)
        await sched.enqueue(_job())
        await anyio.sleep(0.05)
        tg.cancel_scope.cancel()
    assert ran == []


@pytest.mark.parametrize("outcome", ["false", "raises"])
async def test_scheduler_falls_back_to_resume(outcome: str) -> None:
    ran: list[ThreadJob] = []

    async def run_job(job: ThreadJob) -> None:
        ran.append(job)

    async def inject(job: ThreadJob, **_: Any) -> bool:
        if outcome == "raises":
            raise RuntimeError("boom")
        return False

    async with anyio.create_task_group() as tg:
        sched = ThreadScheduler(task_group=tg, run_job=run_job, inject_job=inject)
        await sched.enqueue(_job())
        await anyio.sleep(0.05)
    assert len(ran) == 1


# ── inject_when_idle ────────────────────────────────────────────────────────


class _Pipe:
    def __init__(self) -> None:
        self.sent: list[bytes] = []

    async def send(self, data: bytes) -> None:
        self.sent.append(data)

    async def aclose(self) -> None:
        pass


def _install(sid: str, *, idle: bool) -> tuple[LiveSession, _Pipe]:
    pipe = _Pipe()
    state = ClaudeStreamState()
    state.completed_turns = 1
    state.turn_open = not idle
    live = LiveSession(session_id=sid, state=state, stdin=pipe)
    claude_mod._LIVE_SESSIONS[sid] = live
    claude_mod._SESSION_STDIN[sid] = pipe
    claude_mod._SESSION_BG_STATE[sid] = state
    return live, pipe


@pytest.fixture
def cleanup():
    yield
    for reg in (
        claude_mod._LIVE_SESSIONS,
        claude_mod._SESSION_STDIN,
        claude_mod._SESSION_BG_STATE,
    ):
        reg.pop("sid-inj", None)
    rb._FOLLOWUP_ANCHORS.clear()
    rb._FOLLOWUP_IN_FLIGHT.clear()


async def test_followup_during_active_turn_is_held_then_written(cleanup) -> None:
    live, pipe = _install("sid-inj", idle=False)
    result: dict[str, Any] = {}

    async def go() -> None:
        result["ok"] = await inject_when_idle(
            "sid-inj", "hi", command_uuid="u1", poll_s=0.01
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(go)
        await anyio.sleep(0.1)
        assert pipe.sent == []  # held: the turn is still running (F5)
        live.state.turn_open = False
    assert result["ok"] is True
    assert b'"uuid": "u1"' in pipe.sent[0]
    assert "u1" in live.state.awaiting_injected


async def test_second_followup_waits_for_first_turn_to_start(cleanup) -> None:
    live, pipe = _install("sid-inj", idle=True)
    assert await inject_when_idle("sid-inj", "one", command_uuid="u1", poll_s=0.01)
    done = anyio.Event()

    async def second() -> None:
        await inject_when_idle("sid-inj", "two", command_uuid="u2", poll_s=0.01)
        done.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(second)
        await anyio.sleep(0.1)
        assert len(pipe.sent) == 1  # FIFO: one per turn
        live.state.awaiting_injected.pop("u1")  # u1's turn started and ended
    assert done.is_set() and len(pipe.sent) == 2


async def _held_by_inject_when_idle(sched: ThreadScheduler) -> None:
    """Wait until the scheduler has handed the job to the injector."""
    with anyio.fail_after(2):
        while not sched._injecting:
            await anyio.sleep(0.01)


async def test_935_cancel_from_card_while_inject_when_idle_holds_it(
    cleanup,
) -> None:
    """#935: a follow-up waiting in ``inject_when_idle`` for the turn to end
    is still listed for /cancel; cancelling it from its queued card drops it
    — nothing is written into the session and it never resumes either."""
    live, pipe = _install("sid-inj", idle=False)  # a turn is running
    ran: list[ThreadJob] = []

    async def run_job(job: ThreadJob) -> None:
        ran.append(job)

    async def inject(job: ThreadJob, **kwargs: Any) -> bool:
        return await inject_live_followup(job, **kwargs)

    async with anyio.create_task_group() as tg:
        sched = ThreadScheduler(task_group=tg, run_job=run_job, inject_job=inject)
        await sched.enqueue(_job("sid-inj"))
        await _held_by_inject_when_idle(sched)
        assert [j.progress_ref for j in sched.queued_for_chat(123)] == [
            MessageRef(channel_id=123, message_id=99)
        ]
        with capture_logs() as logs:
            job = await sched.cancel_queued(123, 99)
            assert job is not None
            with anyio.fail_after(2):
                while sched._injecting:
                    await anyio.sleep(0.01)
            live.state.turn_open = False  # the turn ends: nothing to write
            await anyio.sleep(0.3)
        tg.cancel_scope.cancel()
    assert pipe.sent == []
    assert ran == []
    assert sched.queued_for_chat(123) == []
    assert [e for e in logs if e.get("event") == "scheduler.injecting_job_dropped"]


async def test_935_cancel_loses_to_a_claimed_write(cleanup) -> None:
    """#935: once the injector has claimed the job for its write, /cancel
    leaves it alone (it is now the session's next turn)."""
    from untether.scheduler import InjectCancel

    sched = ThreadScheduler(
        task_group=None,  # type: ignore[arg-type]
        run_job=None,  # type: ignore[arg-type]
    )
    job = _job()
    token = sched._take_for_inject(job)
    sched._queued_by_progress[(123, 99)] = job
    assert isinstance(token, InjectCancel) and token.claim()
    assert await sched.cancel_queued(123, 99) is None
    assert not token.cancelled
    # And the other order: a cancelled token can't be claimed.
    other = InjectCancel()
    other.cancelled = True
    assert other.claim() is False


@pytest.mark.parametrize("stopping", ["closing", "steer_closed"])
async def test_injection_after_closing_falls_back(cleanup, stopping: str) -> None:
    """#1765: ``steer_closed`` is set the moment a /cancel begins, so a message
    still queued then resumes as its own run instead of dying in the pipe."""
    live, pipe = _install("sid-inj", idle=True)
    assert claude_mod.is_session_accepting("sid-inj")
    setattr(live, stopping, True)
    assert not claude_mod.is_session_accepting("sid-inj")
    assert (
        await inject_when_idle("sid-inj", "x", command_uuid="u1", poll_s=0.01) is False
    )
    assert pipe.sent == []


async def test_injection_unavailable_without_live_session(cleanup) -> None:
    assert await inject_live_followup(_job("sid-none")) is False
    assert rb._FOLLOWUP_ANCHORS == {}


async def test_non_claude_jobs_never_injected(cleanup) -> None:
    _install("sid-inj", idle=True)
    assert await inject_live_followup(_job("sid-inj", engine="codex")) is False


async def test_awaiting_injected_expires(cleanup) -> None:
    state = ClaudeStreamState()
    state.awaiting_injected["old"] = time.monotonic() - 999
    assert claude_mod._awaiting_injected(state) is False


def test_drain_followup_anchors_returns_leftovers_for_session() -> None:
    ref = MessageRef(channel_id=1, message_id=5)
    ph = MessageRef(channel_id=1, message_id=6)
    rb.register_followup_anchor("a", session_id="s1", reply_to=ref, placeholder=ph)
    rb.register_followup_anchor("b", session_id="s2", reply_to=ref, placeholder=None)
    assert rb.drain_followup_anchors("s1") == [(ref, ph)]
    assert list(rb._FOLLOWUP_ANCHORS) == ["b"]
    rb._FOLLOWUP_ANCHORS.clear()


# ── #1173: several injected lines folded into one turn ─────────────────────


def _fold_state(*uuids: str, turn_open: bool = False):
    from untether.events import EventFactory

    state = ClaudeStreamState()
    state.live_mode = True
    state.completed_turns = 1
    state.turn_open = turn_open
    factory = EventFactory(engine="claude")
    factory.started(ResumeToken(engine="claude", value="sid-fold"), title="claude")
    for n, uuid in enumerate(uuids):
        state.injected_commands[uuid] = time.monotonic() + n
        state.awaiting_injected[uuid] = time.monotonic() + n
    return state, factory


def _lifecycle(uuid: str, cmd_state: str):
    import msgspec

    from untether.schemas import claude as claude_schema

    line = {"type": "command_lifecycle", "command_uuid": uuid, "state": cmd_state}
    return msgspec.json.decode(
        msgspec.json.encode(line), type=claude_schema.StreamJsonMessage
    )


def _absorbed_ids(events: list[Any]) -> list[str]:
    return [
        e.action.detail["absorbed_command_uuid"]
        for e in events
        if getattr(e, "phase", None) == "completed"
        and "absorbed_command_uuid" in (e.action.detail or {})
    ]


def _translate(state, factory, event) -> list[Any]:
    return claude_mod.translate_claude_event(
        event, title="claude", state=state, factory=factory
    )


def test_1252_line_without_own_frame_is_not_guessed(cleanup) -> None:
    state, factory = _fold_state("u1", "u2")
    assert _translate(state, factory, _lifecycle("u2", "started")) == []
    events = claude_mod._open_turn_events(state, factory)
    assert state.turn_command_uuid == "u2"
    # No FIFO inference: u1 had no frame of its own yet, so it still waits.
    assert _absorbed_ids(events) == []
    assert list(state.awaiting_injected) == ["u1"]
    # Its own completed frame absorbs it.
    events = _translate(state, factory, _lifecycle("u1", "completed"))
    assert _absorbed_ids(events) == ["u1"]
    assert claude_mod._awaiting_injected(state) is False
    # The bridge drops u1's anchor, so it is never reported as not run.
    ref = MessageRef(channel_id=1, message_id=5)
    rb.register_followup_anchor(
        "u1", session_id="sid-fold", reply_to=ref, placeholder=None
    )
    for evt in events:
        rb._consume_absorbed_anchor(evt)
    assert rb.drain_followup_anchors("sid-fold") == []


def test_1173_two_started_frames_before_the_turn_opens(cleanup) -> None:
    state, factory = _fold_state("u1", "u2")
    _translate(state, factory, _lifecycle("u1", "started"))
    _translate(state, factory, _lifecycle("u2", "started"))
    events = claude_mod._open_turn_events(state, factory)
    assert state.turn_command_uuid == "u2"
    assert _absorbed_ids(events) == ["u1"]
    assert state.awaiting_injected == {}
    assert state.superseded_started == []


def test_1252_mid_turn_absorbs_each_line_on_its_own_started(cleanup) -> None:
    state, factory = _fold_state("u1", "u2", "u3", turn_open=True)
    events = _translate(state, factory, _lifecycle("u2", "started"))
    assert _absorbed_ids(events) == ["u2"]
    events = _translate(state, factory, _lifecycle("u1", "started"))
    assert _absorbed_ids(events) == ["u1"]
    assert list(state.awaiting_injected) == ["u3"]


def test_1252_capture_sequence_from_issue(cleanup) -> None:
    """#1252 capture (CLI 2.1.327): A running; B, C, D each get queued,
    started and completed before A's completed."""
    state, factory = _fold_state("B", "C", "D", turn_open=True)
    absorbed: list[str] = []
    for uuid in ("B", "C", "D"):
        assert _translate(state, factory, _lifecycle(uuid, "queued")) == []
        absorbed += _absorbed_ids(
            _translate(state, factory, _lifecycle(uuid, "started"))
        )
        assert _translate(state, factory, _lifecycle(uuid, "completed")) == []
    assert _translate(state, factory, _lifecycle("A", "completed")) == []
    assert absorbed == ["B", "C", "D"]
    assert state.awaiting_injected == {}


def test_1252_wakeup_started_is_not_superseded(cleanup) -> None:
    state, factory = _fold_state("u1")
    _translate(state, factory, _lifecycle("wake", "started"))
    _translate(state, factory, _lifecycle("u1", "started"))
    events = claude_mod._open_turn_events(state, factory)
    assert _absorbed_ids(events) == []
    assert state.superseded_started == []
    assert state.turn_reason == "followup"
    assert state.turn_command_uuid == "u1"


def test_1173_completed_without_start_is_absorbed(cleanup) -> None:
    state, factory = _fold_state("u1")
    events = _translate(state, factory, _lifecycle("u1", "completed"))
    assert _absorbed_ids(events) == ["u1"]
    assert state.awaiting_injected == {}


@pytest.mark.parametrize("cmd_state", ["cancelled", "discarded", "refused"])
def test_1173_line_that_never_ran_releases_the_hold_keeps_anchor(
    cleanup, cmd_state: str
) -> None:
    state, factory = _fold_state("u1")
    with capture_logs() as logs:
        events = _translate(state, factory, _lifecycle("u1", cmd_state))
    assert events == []
    assert state.awaiting_injected == {}
    assert "u1" not in state.absorbed_commands
    assert any(
        e["event"] == "claude.live_session.injected_not_run"
        and e["lifecycle_state"] == cmd_state
        for e in logs
    )


def test_1930_a_line_that_never_ran_leaves_the_other_one_unanswered(cleanup) -> None:
    """Cancelled now, that one still gets the note."""
    state, factory = _fold_state("u1", "u2")
    state.unfinished = state.turn_answered = True
    _translate(state, factory, _lifecycle("u1", "refused"))
    assert state.unfinished
    _translate(state, factory, _lifecycle("u2", "refused"))
    assert not state.unfinished


def test_1173_single_line_turn_unchanged(cleanup) -> None:
    state, factory = _fold_state("u1")
    _translate(state, factory, _lifecycle("u1", "started"))
    events = claude_mod._open_turn_events(state, factory)
    assert _absorbed_ids(events) == []
    assert state.turn_command_uuid == "u1"
    # Its own completed frame after the turn opened changes nothing.
    assert _translate(state, factory, _lifecycle("u1", "completed")) == []


# ── end to end ──────────────────────────────────────────────────────────────


async def test_followup_to_live_session_is_injected_not_resumed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The acceptance case: a follow-up while the session is live lands in
    the same process — one spawn, no resume, the reply under the follow-up's
    own message, the queued placeholder replaced by the answer."""
    _watchdog(monkeypatch, post_result_limbo_grace=1.0)
    resumed: list[ThreadJob] = []

    async def run_job(job: ThreadJob) -> None:
        resumed.append(job)

    spawns = 0
    real_run_impl = claude_mod.ClaudeRunner.run_impl

    def counting_run_impl(self, prompt, resume):
        nonlocal spawns
        spawns += 1
        return real_run_impl(self, prompt, resume)

    monkeypatch.setattr(claude_mod.ClaudeRunner, "run_impl", counting_run_impl)
    holder: dict[str, Any] = {}

    async with anyio.create_task_group() as tg:
        sched = ThreadScheduler(
            task_group=tg, run_job=run_job, inject_job=inject_live_followup
        )

        async def follow_up() -> None:
            with anyio.fail_after(20):
                while True:
                    live = claude_mod.get_live_session(SID)
                    if live is not None and live.idle:
                        break
                    await anyio.sleep(0.02)
            await sched.enqueue(_job())

        async def drive() -> None:
            holder["transport"] = await _drive("followup")

        tg.start_soon(follow_up)
        tg.start_soon(drive)

    transport = holder["transport"]
    assert resumed == []
    assert spawns == 1
    # With final_notify off, the answer edits the "⏳ queued" placeholder in
    # place (the follow-up's own message thread), exactly like a normal run's
    # final edits its progress message.
    placeholder = MessageRef(channel_id=123, message_id=99)
    edits = [c for c in transport.edit_calls if "ECHO: again" in c["message"].text]
    assert edits and edits[-1]["ref"] == placeholder
    # #798: the injected follow-up's final shows "✓ turn complete" too.
    assert TURN_COMPLETE_MARKER in edits[-1]["message"].text
    assert rb._FOLLOWUP_ANCHORS == {}
    os.environ.pop("FAKE_CLAUDE_SCENARIO", None)


async def test_795_wake_turn_replies_to_the_followup_that_launched_the_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#795: a follow-up injected into the live session launches a background
    task; the task's 🔔 wake message replies to that follow-up (msg 20), not
    to the run's first prompt (msg 10)."""
    _watchdog(monkeypatch, post_result_limbo_grace=1.0)

    async def run_job(job: ThreadJob) -> None:  # pragma: no cover
        raise AssertionError("follow-up should be injected, not resumed")

    holder: dict[str, Any] = {}
    async with anyio.create_task_group() as tg:
        sched = ThreadScheduler(
            task_group=tg, run_job=run_job, inject_job=inject_live_followup
        )

        async def follow_up() -> None:
            with anyio.fail_after(20):
                while True:
                    live = claude_mod.get_live_session(SID)
                    if live is not None and live.idle:
                        break
                    await anyio.sleep(0.02)
            await sched.enqueue(_job(text="launch it"))

        async def drive() -> None:
            holder["transport"] = await _drive("followup_launches_bg", wake_s=0.5)

        tg.start_soon(follow_up)
        tg.start_soon(drive)

    transport = holder["transport"]
    wake = next(c for c in transport.send_calls if "GOT: B2" in c["message"].text)
    assert "Background task finished — bg b2" in wake["message"].text
    assert wake["options"].reply_to.message_id == 20
    os.environ.pop("FAKE_CLAUDE_SCENARIO", None)


async def test_scheduler_offers_next_job_while_a_live_run_is_in_flight() -> None:
    """Regression (found on @untether_dev_bot): the worker awaited run_job for
    the whole live run, so a follow-up for the same session never reached the
    injector until the session closed and then resumed in a new process."""
    ran: list[str] = []
    injected: list[str] = []
    release = anyio.Event()

    async def run_job(job: ThreadJob) -> None:
        ran.append(job.text)
        if job.text == "first":
            await release.wait()  # a live run: lasts until its session closes

    async def inject(job: ThreadJob, **_: Any) -> bool:
        if job.text == "first":
            return False
        injected.append(job.text)
        return True

    async with anyio.create_task_group() as tg:
        sched = ThreadScheduler(task_group=tg, run_job=run_job, inject_job=inject)
        sched._live_pump_interval_s = 0.01
        await sched.enqueue(_job(text="first"))
        await anyio.sleep(0.05)
        await sched.enqueue(_job(text="second"))
        with anyio.fail_after(2):
            while not injected:
                await anyio.sleep(0.01)
        release.set()
    assert ran == ["first"]
    assert injected == ["second"]


async def test_scheduler_pump_keeps_job_queued_when_not_injectable() -> None:
    ran: list[str] = []
    release = anyio.Event()
    attempts = 0

    async def run_job(job: ThreadJob) -> None:
        ran.append(job.text)
        if job.text == "first":
            await release.wait()

    async def inject(job: ThreadJob, **_: Any) -> bool:
        nonlocal attempts
        if job.text == "second":
            attempts += 1
        return False

    async with anyio.create_task_group() as tg:
        sched = ThreadScheduler(task_group=tg, run_job=run_job, inject_job=inject)
        sched._live_pump_interval_s = 0.01
        await sched.enqueue(_job(text="first"))
        await anyio.sleep(0.03)
        await sched.enqueue(_job(text="second"))
        # Poll rather than sleep a fixed 0.1s: under full-suite load two pump
        # ticks may not fit in a fixed window.
        with anyio.fail_after(5):
            while attempts < 2:
                await anyio.sleep(0.01)
        assert ran == ["first"] and attempts >= 2
        assert sched.queued_for_chat(123)  # still cancellable while queued
        release.set()
    assert ran == ["first", "second"]


async def test_injects_when_chat_options_unchanged(cleanup) -> None:
    from untether.runners.run_options import EngineRunOptions

    live, pipe = _install("sid-inj", idle=True)
    live.state.spawn_run_options = EngineRunOptions(permission_mode="plan")

    async def same(job: ThreadJob) -> EngineRunOptions:
        return EngineRunOptions(permission_mode="plan")

    assert await inject_live_followup(_job("sid-inj"), options_for=same) is True
    assert len(pipe.sent) == 1


async def test_changed_chat_options_close_session_instead_of_injecting(
    cleanup,
) -> None:
    """Found on the dev bot: after /planmode off, a follow-up injected into
    the still-live plan-mode process ran under the old mode."""
    from untether.runners.run_options import EngineRunOptions

    live, pipe = _install("sid-inj", idle=True)
    live.state.spawn_run_options = EngineRunOptions(permission_mode="plan")
    closed: list[bool] = []

    async def aclose() -> None:
        closed.append(True)

    pipe.aclose = aclose  # type: ignore[method-assign]

    async def changed(job: ThreadJob) -> EngineRunOptions:
        return EngineRunOptions(permission_mode="acceptEdits")

    assert await inject_live_followup(_job("sid-inj"), options_for=changed) is False
    assert pipe.sent == []
    assert closed == [True]
    assert live.state.live_close_reason == "options_changed"


@pytest.mark.parametrize("what", ["options", "folder"])
async def test_1918_a_process_that_took_over_is_not_closed_for_the_old_one(
    cleanup, what: str
) -> None:
    """The compared process exits while the settings are read; the one that
    resumed the session has the right ones already."""
    from untether.runners.run_options import EngineRunOptions

    wanted, folder = EngineRunOptions(permission_mode="acceptEdits"), Path("/new")
    old, _ = _install("sid-inj", idle=True)
    old.state.spawn_run_options, old.state.spawn_cwd = wanted, folder
    if what == "options":
        old.state.spawn_run_options = EngineRunOptions(permission_mode="plan")
    else:
        old.state.spawn_cwd = Path("/old")
    now: list[Any] = []

    def take_over() -> None:
        if not now:
            now.append(_install("sid-inj", idle=True))
            state = now[0][0].state
            state.spawn_run_options, state.spawn_cwd = wanted, folder

    async def options_for(job: ThreadJob) -> EngineRunOptions:
        if what == "options":
            take_over()
        return wanted

    async def cwd_for(job: ThreadJob) -> Path:
        if what == "folder":
            take_over()
        return folder

    async def inject() -> bool:
        return await inject_live_followup(
            _job("sid-inj"), options_for=options_for, cwd_for=cwd_for
        )

    # Not written either: it can be another chat's. The next try checks that.
    assert not await inject()
    ((live, pipe),) = now
    assert live.state.live_close_reason is None and pipe.sent == []
    assert await inject() and len(pipe.sent) == 1


def _retire_claude_level(monkeypatch) -> None:
    """Simulate a future retired Claude reasoning level (live sessions are
    Claude-only, so a stale Codex level can't reach them) (#416)."""
    from untether.telegram import engine_overrides

    monkeypatch.setitem(
        engine_overrides._ENGINE_REASONING_LEVELS, "claude", ("low", "medium", "high")
    )


async def test_stale_reasoning_does_not_fake_options_changed(
    cleanup, monkeypatch
) -> None:
    """#416: spawn options and follow-up options both come from the
    sanitising resolver, so a retired level compares equal."""
    from untether.runners.run_options import EngineRunOptions
    from untether.telegram.engine_overrides import drop_unsupported_reasoning

    _retire_claude_level(monkeypatch)
    live, pipe = _install("sid-inj", idle=True)
    live.state.spawn_run_options = drop_unsupported_reasoning(
        "claude", EngineRunOptions(reasoning="retired-level", permission_mode="plan")
    )

    async def resolver_equivalent(job: ThreadJob) -> EngineRunOptions | None:
        return drop_unsupported_reasoning(
            "claude",
            EngineRunOptions(reasoning="retired-level", permission_mode="plan"),
        )

    assert (
        await inject_live_followup(_job("sid-inj"), options_for=resolver_equivalent)
        is True
    )
    assert len(pipe.sent) == 1
    assert live.state.live_close_reason != "options_changed"


async def test_raw_vs_sanitised_options_would_mismatch(cleanup, monkeypatch) -> None:
    """#416 negative control: raw (unsanitised) follow-up options WOULD close
    the session — why sanitising must happen in the producer, not only in the
    executor."""
    from untether.runners.run_options import EngineRunOptions
    from untether.telegram.engine_overrides import drop_unsupported_reasoning

    _retire_claude_level(monkeypatch)
    live, pipe = _install("sid-inj", idle=True)
    live.state.spawn_run_options = drop_unsupported_reasoning(
        "claude", EngineRunOptions(reasoning="retired-level", permission_mode="plan")
    )

    async def aclose() -> None:
        return None

    pipe.aclose = aclose  # type: ignore[method-assign]

    async def raw(job: ThreadJob) -> EngineRunOptions:
        return EngineRunOptions(reasoning="retired-level", permission_mode="plan")

    assert await inject_live_followup(_job("sid-inj"), options_for=raw) is False
    assert live.state.live_close_reason == "options_changed"


def test_options_changed_notice_wording() -> None:
    assert rb._live_closing_notice("options_changed", ["x"]) == (
        "\N{GEAR}\N{VARIATION SELECTOR-16} Settings changed — stopping 1 "
        "background task: x. Your message starts with the new settings."
    )


async def test_838_followup_injection_never_checks_guard(cleanup, monkeypatch) -> None:
    """#838: a live follow-up writes into an existing process — no spawn, so
    the pre-spawn guard is never consulted (even at the ceiling)."""
    from untether.runner import JsonlSubprocessRunner

    def _boom(self, resume):
        raise AssertionError("pre-spawn guard consulted for a live follow-up")

    monkeypatch.setattr(JsonlSubprocessRunner, "_check_prespawn_ram_guard", _boom)
    _live, pipe = _install("sid-inj", idle=True)
    assert await inject_live_followup(_job("sid-inj")) is True
    assert len(pipe.sent) == 1


async def test_835_human_followup_into_unattended_session_resumes_fresh(
    cleanup,
) -> None:
    """#835: a human reply into a still-live cron process is not written into
    it (its approvals would be denied); the options differ by the unattended
    marker, so the session closes and the reply resumes attended."""
    from untether.runners.run_options import EngineRunOptions

    live, pipe = _install("sid-inj", idle=True)
    live.state.spawn_run_options = EngineRunOptions(
        permission_mode="default", unattended_trigger="cron:c1"
    )
    closed: list[bool] = []

    async def aclose() -> None:
        closed.append(True)

    pipe.aclose = aclose  # type: ignore[method-assign]

    async def human(job: ThreadJob) -> EngineRunOptions:
        return EngineRunOptions(permission_mode="default")

    assert await inject_live_followup(_job("sid-inj"), options_for=human) is False
    assert pipe.sent == []
    assert closed == [True]
    assert live.state.live_close_reason == "options_changed"


async def test_835_busy_steer_keeps_the_turn_unattended(cleanup) -> None:
    """#835 (documented): a /steer into a *busy* cron turn is folded into the
    unattended process — that turn's approvals stay denied (fail closed);
    only an idle session is isolated (options_changed)."""
    from untether.runners.claude import steer_into_session
    from untether.runners.run_options import EngineRunOptions

    live, pipe = _install("sid-inj", idle=False)
    live.state.spawn_run_options = EngineRunOptions(unattended_trigger="cron:c1")
    live.state.unattended_trigger = "cron:c1"
    out = await steer_into_session(
        "sid-inj", "also do X", command_uuid="u835", run_options=EngineRunOptions()
    )
    assert out == "steered"
    assert len(pipe.sent) == 1
    assert live.state.unattended_trigger == "cron:c1"

    live.state.turn_open = False  # idle now → isolated
    out = await steer_into_session(
        "sid-inj", "again", command_uuid="u836", run_options=EngineRunOptions()
    )
    assert out == "options_changed"


async def test_743_reply_to_cron_session_with_model_override_closes_options_changed(
    cleanup,
) -> None:
    """#743 D2: a reply to a cron run uses the chat's model, so a live session
    spawned with the cron's model closes (options_changed) and resumes."""
    from untether.runners.run_options import EngineRunOptions

    live, pipe = _install("sid-inj", idle=True)
    live.state.spawn_run_options = EngineRunOptions(
        model="haiku", permission_mode="plan-auto"
    )
    closed: list[bool] = []

    async def aclose() -> None:
        closed.append(True)

    pipe.aclose = aclose  # type: ignore[method-assign]

    async def chat(job: ThreadJob) -> EngineRunOptions:
        return EngineRunOptions()

    assert await inject_live_followup(_job("sid-inj"), options_for=chat) is False
    assert closed == [True]
    assert live.state.live_close_reason == "options_changed"


async def test_743_cron_without_overrides_still_injects(cleanup) -> None:
    from untether.runners.run_options import EngineRunOptions

    live, pipe = _install("sid-inj", idle=True)
    live.state.spawn_run_options = EngineRunOptions(model="opus")

    async def chat(job: ThreadJob) -> EngineRunOptions:
        return EngineRunOptions(model="opus")

    assert await inject_live_followup(_job("sid-inj"), options_for=chat) is True
    assert len(pipe.sent) == 1


# ── #835: a human reply to a running cron turn resumes attended ──────────────


def _cron_context():
    from untether.context import RunContext

    return RunContext(
        project="proj",
        branch="feat",
        trigger_source="cron:nightly",
        permission_mode="bypassPermissions",
        model="claude-cron-model",
        reasoning="high",
    )


async def _reply_to_running_cron_turn(running_task) -> ThreadJob:
    """Drive ``send_with_resume`` (the ResumeResolver's reply-to-running-task
    path) and return the ThreadJob it enqueues."""
    from tests.telegram_fakes import FakeTransport, make_cfg
    from untether.telegram.loop import send_with_resume

    jobs: list[ThreadJob] = []

    async def enqueue(
        chat_id, user_msg_id, text, resume, context, thread_id, session_key, ref
    ) -> None:
        jobs.append(
            ThreadJob(
                chat_id=chat_id,
                user_msg_id=user_msg_id,
                text=text,
                resume_token=resume,
                context=context,
                thread_id=thread_id,
                session_key=session_key,
                progress_ref=ref,
            )
        )

    await send_with_resume(
        make_cfg(FakeTransport()), enqueue, running_task, 123, 20, None, None, "hi"
    )
    assert len(jobs) == 1
    return jobs[0]


def _chat_options_for(job: ThreadJob):
    """Mirror of loop.run_main_loop's ``_job_run_options``: the chat's own
    options (here: plan mode) with the job context's trigger overrides."""
    from untether.runners.run_options import EngineRunOptions
    from untether.telegram.loop import _apply_trigger_overrides

    async def options_for(j: ThreadJob):
        return _apply_trigger_overrides(
            EngineRunOptions(permission_mode="plan"),
            j.context,
            engine=j.resume_token.engine,
            log=False,
        )

    return options_for


async def test_835_reply_to_running_cron_turn_strips_trigger_context() -> None:
    from untether.context import RunContext

    running = rb.RunningTask(context=_cron_context())
    running.resume = ResumeToken(engine="claude", value="sid-inj")
    job = await _reply_to_running_cron_turn(running)
    assert job.context == RunContext(project="proj", branch="feat")
    options = await _chat_options_for(job)(job)
    assert options is not None
    assert options.unattended_trigger is None
    # The cron's own overrides don't leak into the human's run.
    assert options.permission_mode == "plan"
    assert options.model is None
    assert options.reasoning is None


async def test_835_reply_to_running_cron_turn_closes_live_process(cleanup) -> None:
    """A human reply never goes into the cron's unattended live process: the
    options differ (``unattended_trigger`` + the cron overrides), so the
    process is closed once idle and the reply resumes attended."""
    from untether.runners.run_options import EngineRunOptions
    from untether.telegram.loop import _apply_trigger_overrides

    live, pipe = _install("sid-inj", idle=True)
    live.state.spawn_run_options = _apply_trigger_overrides(
        EngineRunOptions(permission_mode="plan"),
        _cron_context(),
        engine="claude",
        log=False,
    )
    assert live.state.spawn_run_options.unattended_trigger == "cron:nightly"

    async def aclose() -> None:
        return None

    pipe.aclose = aclose  # type: ignore[method-assign]
    running = rb.RunningTask(context=_cron_context())
    running.resume = ResumeToken(engine="claude", value="sid-inj")
    job = await _reply_to_running_cron_turn(running)

    injected = await inject_live_followup(job, options_for=_chat_options_for(job))
    assert injected is False
    assert pipe.sent == []
    assert live.state.live_close_reason == "options_changed"


async def test_835_raw_cron_context_would_inject_unattended(cleanup) -> None:
    """Negative control (the bug): reusing the running task's raw context
    makes the follow-up's options equal the cron process's spawn options, so
    the human turn would be written into the unattended process."""
    from untether.runners.run_options import EngineRunOptions
    from untether.telegram.loop import _apply_trigger_overrides

    live, pipe = _install("sid-inj", idle=True)
    live.state.spawn_run_options = _apply_trigger_overrides(
        EngineRunOptions(permission_mode="plan"),
        _cron_context(),
        engine="claude",
        log=False,
    )
    raw = ThreadJob(
        chat_id=123,
        user_msg_id=20,
        text="hi",
        resume_token=ResumeToken(engine="claude", value="sid-inj"),
        context=_cron_context(),
    )
    assert await inject_live_followup(raw, options_for=_chat_options_for(raw)) is True
    assert len(pipe.sent) == 1


async def test_835_reply_to_attended_run_keeps_context_identity() -> None:
    from untether.context import RunContext

    ctx = RunContext(project="proj", branch="feat")
    running = rb.RunningTask(context=ctx)
    running.resume = ResumeToken(engine="claude", value="sid-x")
    job = await _reply_to_running_cron_turn(running)
    assert job.context is ctx


# ── #921 in-flight anchor ownership ─────────────────────────────────────────

_RESEND = "please send it again"


def _ref(msg: int = 5) -> MessageRef:
    return MessageRef(channel_id=1, message_id=msg)


def test_921_drain_skips_in_flight_anchor(cleanup) -> None:
    rb.register_followup_anchor(
        "a", session_id="s1", reply_to=_ref(5), placeholder=None, in_flight=True
    )
    rb.register_followup_anchor(
        "b", session_id="s1", reply_to=_ref(6), placeholder=None
    )
    assert rb.drain_followup_anchors("s1") == [(_ref(6), None)]
    assert list(rb._FOLLOWUP_ANCHORS) == ["a"]


def test_921_settle_not_written_pops_and_signals(cleanup) -> None:
    rb.register_followup_anchor(
        "a", session_id="s1", reply_to=_ref(), placeholder=None, in_flight=True
    )
    flight = rb._FOLLOWUP_IN_FLIGHT["a"]
    rb.settle_followup_anchor("a", written=False)
    assert rb._FOLLOWUP_ANCHORS == {}
    assert rb._FOLLOWUP_IN_FLIGHT == {}
    assert flight.settled.is_set() and flight.written is False


def test_921_settle_written_keeps_anchor(cleanup) -> None:
    rb.register_followup_anchor(
        "a", session_id="s1", reply_to=_ref(), placeholder=None, in_flight=True
    )
    flight = rb._FOLLOWUP_IN_FLIGHT["a"]
    rb.settle_followup_anchor("a", written=True)
    assert flight.settled.is_set() and flight.written is True
    assert rb._FOLLOWUP_IN_FLIGHT == {}
    # Written but never ran: the run-end sweep still owns telling the user.
    assert rb.drain_followup_anchors("s1") == [(_ref(), None)]


def test_921_settle_unknown_uuid_is_noop(cleanup) -> None:
    rb.register_followup_anchor("b", session_id="s1", reply_to=_ref(), placeholder=None)
    rb.settle_followup_anchor("missing", written=False)
    rb.settle_followup_anchor("missing", written=True)
    assert list(rb._FOLLOWUP_ANCHORS) == ["b"]
    assert rb._FOLLOWUP_IN_FLIGHT == {}


async def test_921_inject_failure_settles_and_requeues(cleanup) -> None:
    """The session goes away while the follow-up waits for the turn to end:
    inject returns False and leaves nothing behind in either registry."""
    _install("sid-inj", idle=False)
    result: dict[str, Any] = {}

    async def go() -> None:
        result["ok"] = await inject_live_followup(_job("sid-inj"))

    async with anyio.create_task_group() as tg:
        tg.start_soon(go)
        with anyio.fail_after(2):
            while not rb._FOLLOWUP_IN_FLIGHT:
                await anyio.sleep(0.01)
        claude_mod._LIVE_SESSIONS.pop("sid-inj", None)
    assert result["ok"] is False
    assert rb._FOLLOWUP_ANCHORS == {}
    assert rb._FOLLOWUP_IN_FLIGHT == {}


async def test_921_inject_exception_still_settles(
    cleanup, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install("sid-inj", idle=True)

    async def boom(*_a: Any, **_k: Any) -> bool:
        assert rb._FOLLOWUP_IN_FLIGHT  # registered as in flight
        raise RuntimeError("boom")

    monkeypatch.setattr(claude_mod, "inject_when_idle", boom)
    with pytest.raises(RuntimeError, match="boom"):
        await inject_live_followup(_job("sid-inj"))
    assert rb._FOLLOWUP_ANCHORS == {}
    assert rb._FOLLOWUP_IN_FLIGHT == {}


async def test_921_written_inject_keeps_anchor_not_in_flight(
    cleanup, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install("sid-inj", idle=True)
    seen: list[bool] = []

    async def wrote(*_a: Any, **_k: Any) -> bool:
        seen.append(bool(rb._FOLLOWUP_IN_FLIGHT))
        return True

    monkeypatch.setattr(claude_mod, "inject_when_idle", wrote)
    assert await inject_live_followup(_job("sid-inj")) is True
    assert seen == [True]
    assert len(rb._FOLLOWUP_ANCHORS) == 1
    assert rb._FOLLOWUP_IN_FLIGHT == {}


async def test_921_settle_wait_logs_requeued_when_writer_falls_back(cleanup) -> None:
    rb.register_followup_anchor(
        "a", session_id="s1", reply_to=_ref(), placeholder=None, in_flight=True
    )

    async def writer() -> None:
        await anyio.sleep(0.05)
        rb.settle_followup_anchor("a", written=False)

    with capture_logs() as logs:
        async with anyio.create_task_group() as tg:
            tg.start_soon(writer)
            await rb._await_in_flight_followups("s1")
    events = [e["event"] for e in logs]
    assert "claude.live_session.followup_requeued" in events
    assert "claude.live_session.followup_settle_timeout" not in events
    assert rb.drain_followup_anchors("s1") == []


async def test_921_settle_wait_silent_when_writer_wrote(cleanup) -> None:
    rb.register_followup_anchor(
        "a", session_id="s1", reply_to=_ref(), placeholder=None, in_flight=True
    )

    async def writer() -> None:
        await anyio.sleep(0.05)
        rb.settle_followup_anchor("a", written=True)

    with capture_logs() as logs:
        async with anyio.create_task_group() as tg:
            tg.start_soon(writer)
            await rb._await_in_flight_followups("s1")
    events = {e["event"] for e in logs}
    assert not events & {
        "claude.live_session.followup_requeued",
        "claude.live_session.followup_settle_timeout",
    }
    # Written and the session is gone: the sweep's drain now reports it.
    assert rb.drain_followup_anchors("s1") == [(_ref(), None)]


async def test_921_settle_wait_ignores_other_sessions(cleanup) -> None:
    rb.register_followup_anchor(
        "a", session_id="other", reply_to=_ref(), placeholder=None, in_flight=True
    )
    with anyio.fail_after(0.5), capture_logs() as logs:
        await rb._await_in_flight_followups("s1")
    assert logs == []
    assert "a" in rb._FOLLOWUP_IN_FLIGHT


@pytest.mark.parametrize("live_owner", [False, True])
async def test_921_settle_timeout_leaves_anchor_for_writer(
    cleanup, monkeypatch: pytest.MonkeyPatch, live_owner: bool
) -> None:
    """A writer still in flight after the bound keeps its anchor (no notice).
    With a newer live owner of the same session id (#816) that is expected:
    the line goes into the new process, whose router consumes the anchor."""
    monkeypatch.setattr(rb, "_FOLLOWUP_SETTLE_S", 0.05)
    if live_owner:
        _install("sid-inj", idle=False)
    rb.register_followup_anchor(
        "a", session_id="sid-inj", reply_to=_ref(), placeholder=None, in_flight=True
    )
    with capture_logs() as logs:
        await rb._await_in_flight_followups("sid-inj")
    timeouts = [
        e for e in logs if e["event"] == "claude.live_session.followup_settle_timeout"
    ]
    assert len(timeouts) == 1
    assert timeouts[0]["live_owner_present"] is live_owner
    assert timeouts[0]["log_level"] == "info"
    assert rb.drain_followup_anchors("sid-inj") == []  # left for the writer
    assert "a" in rb._FOLLOWUP_ANCHORS
    rb.settle_followup_anchor("a", written=False)
    assert rb._FOLLOWUP_ANCHORS == {} and rb._FOLLOWUP_IN_FLIGHT == {}


def _all_texts(transport: Any) -> list[str]:
    return [c["message"].text for c in transport.send_calls] + [
        c["message"].text for c in transport.edit_calls
    ]


async def _cancel_once_in_flight(
    running_tasks: dict[MessageRef, rb.RunningTask], *, enqueue: Any
) -> None:
    """Wait for the first turn to be running, queue a follow-up, wait until
    its inject has registered the anchor, then /cancel the run."""
    with anyio.fail_after(20):
        while True:
            live = claude_mod.get_live_session(SID)
            if live is not None and live.state.turn_open:
                break
            await anyio.sleep(0.02)
        await enqueue()
        while not rb._FOLLOWUP_ANCHORS:
            await anyio.sleep(0.01)
        while not running_tasks:
            await anyio.sleep(0.01)
    (_, task), *_ = rb.unique_running_tasks(running_tasks)
    task.cancel_requested.set()


async def test_921_cancel_while_followup_waits_does_not_ask_to_resend(
    cleanup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The acceptance case: /cancel lands while a queued follow-up waits for
    the running turn to end. The follow-up is re-dispatched (resume path), so
    the user must NOT be told to send it again, and nothing WARNs."""
    _watchdog(monkeypatch)
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "followup")
    monkeypatch.setenv("FAKE_CLAUDE_RESULT_DELAY_S", "3")
    resumed: list[ThreadJob] = []

    async def run_job(job: ThreadJob) -> None:
        resumed.append(job)

    running_tasks: dict[MessageRef, rb.RunningTask] = {}
    holder: dict[str, Any] = {}
    with capture_logs() as logs:
        async with anyio.create_task_group() as tg:
            sched = ThreadScheduler(
                task_group=tg, run_job=run_job, inject_job=inject_live_followup
            )

            async def drive() -> None:
                holder["transport"] = await _drive(
                    "followup", running_tasks=running_tasks
                )

            tg.start_soon(drive)
            await _cancel_once_in_flight(
                running_tasks, enqueue=lambda: sched.enqueue(_job())
            )

    texts = _all_texts(holder["transport"])
    assert not [t for t in texts if _RESEND in t]
    assert [j.user_msg_id for j in resumed] == [20]  # the resume fallback, once
    assert rb._FOLLOWUP_ANCHORS == {}
    assert rb._FOLLOWUP_IN_FLIGHT == {}
    events = [e["event"] for e in logs]
    assert "claude.live_session.inject_unavailable" in events
    assert "claude.live_session.followup_requeued" in events
    assert "claude.live_session.followup_not_run" not in events


async def test_921_written_followup_whose_session_dies_still_warns(
    cleanup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative control: a follow-up that WAS written into the session but
    never got a turn (the run was cancelled first) still gets the notice and
    the WARN — it really didn't run."""
    _watchdog(monkeypatch)
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "followup")
    monkeypatch.setenv("FAKE_CLAUDE_RESULT_DELAY_S", "3")

    async def wrote_nothing(*_a: Any, **_k: Any) -> bool:
        return True  # "written" — but nothing reaches the fake CLI

    monkeypatch.setattr(claude_mod, "inject_when_idle", wrote_nothing)
    # #823: record the message kind each edit runs under.
    from tests import telegram_fakes
    from untether.transport import current_message_kind

    edit_kinds: dict[MessageRef, list[str | None]] = {}
    base_edit = telegram_fakes.FakeTransport.edit

    async def edit(self, *, ref, message, wait=True):  # type: ignore[no-untyped-def]
        edit_kinds.setdefault(ref, []).append(current_message_kind())
        return await base_edit(self, ref=ref, message=message, wait=wait)

    monkeypatch.setattr(telegram_fakes.FakeTransport, "edit", edit)

    async def run_job(job: ThreadJob) -> None:  # pragma: no cover
        raise AssertionError("an injected follow-up must not resume")

    running_tasks: dict[MessageRef, rb.RunningTask] = {}
    holder: dict[str, Any] = {}
    with capture_logs() as logs:
        async with anyio.create_task_group() as tg:
            sched = ThreadScheduler(
                task_group=tg, run_job=run_job, inject_job=inject_live_followup
            )

            async def drive() -> None:
                holder["transport"] = await _drive(
                    "followup", running_tasks=running_tasks
                )

            tg.start_soon(drive)
            await _cancel_once_in_flight(
                running_tasks, enqueue=lambda: sched.enqueue(_job())
            )

    transport = holder["transport"]
    placeholder = MessageRef(channel_id=123, message_id=99)
    notices = [c for c in transport.edit_calls if _RESEND in c["message"].text]
    assert notices and notices[-1]["ref"] == placeholder
    assert notices[-1]["message"].text == (
        "\N{WARNING SIGN} The session ended before this message ran "
        "— please send it again."
    )
    warns = [e for e in logs if e["event"] == "claude.live_session.followup_not_run"]
    assert len(warns) == 1 and warns[0]["log_level"] == "warning"
    assert rb._FOLLOWUP_ANCHORS == {}
    assert rb._FOLLOWUP_IN_FLIGHT == {}
    # #823: a failed notice edit names its surface, not ``kind=None``.
    assert edit_kinds[placeholder][-1] == "followup_notice"


# ── #996: a context change (/ctx set, /ctx clear) never injects ─────────────


def _closing_pipe(pipe: _Pipe) -> list[bool]:
    closed: list[bool] = []

    async def aclose() -> None:
        closed.append(True)

    pipe.aclose = aclose  # type: ignore[method-assign]
    return closed


def _cwd(path: Any):
    async def cwd_for(job: ThreadJob) -> Any:
        if isinstance(path, Exception):
            raise path
        return path

    return cwd_for


async def test_996_same_cwd_still_injects(cleanup, tmp_path) -> None:
    live, pipe = _install("sid-inj", idle=True)
    live.state.spawn_cwd = tmp_path / "proj-a"
    ok = await inject_live_followup(_job("sid-inj"), cwd_for=_cwd(tmp_path / "proj-a"))
    assert ok is True
    assert len(pipe.sent) == 1


async def test_996_no_project_on_both_sides_still_injects(cleanup) -> None:
    """No /ctx binding: spawned in Untether's own cwd (None) and the chat
    still resolves to None — the ordinary follow-up keeps injecting."""
    _live, pipe = _install("sid-inj", idle=True)
    assert await inject_live_followup(_job("sid-inj"), cwd_for=_cwd(None)) is True
    assert len(pipe.sent) == 1


@pytest.mark.parametrize(
    ("spawned", "wanted"),
    [
        pytest.param(None, "proj-b", id="ctx-set-from-no-project"),
        pytest.param("proj-a", "proj-b", id="ctx-set-other-project"),
        pytest.param("proj-a", None, id="ctx-clear"),
    ],
)
async def test_996_changed_context_closes_instead_of_injecting(
    cleanup, tmp_path, spawned: str | None, wanted: str | None
) -> None:
    """The bug: after /ctx set the next prompt was written into the idle live
    process and ran in the old cwd. It must close (options_changed) so the
    message resumes the session in the new directory."""
    live, pipe = _install("sid-inj", idle=True)
    live.state.spawn_cwd = tmp_path / spawned if spawned else None
    closed = _closing_pipe(pipe)
    want = tmp_path / wanted if wanted else None
    with capture_logs() as logs:
        ok = await inject_live_followup(_job("sid-inj"), cwd_for=_cwd(want))
    assert ok is False
    assert pipe.sent == []
    assert closed == [True]
    assert live.state.live_close_reason == "options_changed"
    (event,) = [e for e in logs if e["event"] == "claude.live_session.context_changed"]
    assert event["log_level"] == "info"
    assert event["closed"] is True
    assert event["spawn_cwd"] == (str(tmp_path / spawned) if spawned else None)
    assert event["cwd"] == (str(want) if want else None)


async def test_996_unresolvable_context_closes_instead_of_injecting(
    cleanup, tmp_path
) -> None:
    """A context that no longer resolves (project removed from the config,
    worktree error) must not fall through to a write into the old cwd: the
    session closes and the resume path reports the error."""
    live, pipe = _install("sid-inj", idle=True)
    live.state.spawn_cwd = tmp_path / "proj-a"
    closed = _closing_pipe(pipe)
    with capture_logs() as logs:
        ok = await inject_live_followup(
            _job("sid-inj"), cwd_for=_cwd(RuntimeError("unknown project"))
        )
    assert ok is False
    assert pipe.sent == [] and closed == [True]
    (event,) = [e for e in logs if e["event"] == "claude.live_session.context_changed"]
    assert event["resolve_error"] == "RuntimeError"


async def test_996_mid_turn_context_change_waits_then_closes(cleanup, tmp_path) -> None:
    """Mid-turn the close is refused (only_if_idle) and nothing is written —
    the scheduler re-offers the job; once the turn ends the session closes.
    The refused attempts don't spam INFO."""
    live, pipe = _install("sid-inj", idle=False)
    live.state.spawn_cwd = tmp_path / "proj-a"
    closed = _closing_pipe(pipe)
    cwd_for = _cwd(tmp_path / "proj-b")
    with capture_logs() as logs:
        assert await inject_live_followup(_job("sid-inj"), cwd_for=cwd_for) is False
    assert pipe.sent == [] and closed == []
    assert not live.closing
    (event,) = [e for e in logs if e["event"] == "claude.live_session.context_changed"]
    assert event["log_level"] == "debug" and event["closed"] is False

    live.state.turn_open = False  # the turn ended
    assert await inject_live_followup(_job("sid-inj"), cwd_for=cwd_for) is False
    assert pipe.sent == [] and closed == [True]
    assert live.state.live_close_reason == "options_changed"


async def test_996_live_process_records_its_spawn_cwd_and_ctx_change_resumes(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """End to end (real ClaudeRunner + fake CLI): the live process records
    the cwd it was spawned in; a follow-up whose context resolves elsewhere
    is not written into it — the session closes and the job takes the
    resume path (one resume, no injection)."""
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    _watchdog(monkeypatch, post_result_limbo_grace=1.0)
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    proj_a.mkdir()
    proj_b.mkdir()
    resumed: list[ThreadJob] = []
    seen_spawn_cwd: list[Any] = []

    async def run_job(job: ThreadJob) -> None:
        resumed.append(job)

    async def follow_up(sched: ThreadScheduler) -> None:
        with anyio.fail_after(20):
            while True:
                live = claude_mod.get_live_session(SID)
                if live is not None and live.idle:
                    break
                await anyio.sleep(0.02)
        seen_spawn_cwd.append(live.state.spawn_cwd)
        await sched.enqueue(_job())

    async def drive() -> None:
        token = set_run_base_dir(proj_a)
        try:
            await _drive("followup")
        finally:
            reset_run_base_dir(token)

    with capture_logs() as logs:
        async with anyio.create_task_group() as tg:
            sched = ThreadScheduler(
                task_group=tg,
                run_job=run_job,
                inject_job=functools.partial(
                    inject_live_followup, cwd_for=_cwd(proj_b)
                ),
            )
            tg.start_soon(follow_up, sched)
            tg.start_soon(drive)

    assert seen_spawn_cwd == [proj_a]
    assert [j.text for j in resumed] == ["again"]
    assert not any(e["event"] == "claude.live_session.injected" for e in logs)
    changed = [e for e in logs if e["event"] == "claude.live_session.context_changed"]
    assert changed and changed[-1]["closed"] is True
    assert rb._FOLLOWUP_ANCHORS == {}
    os.environ.pop("FAKE_CLAUDE_SCENARIO", None)


async def test_996_steer_into_idle_session_in_other_cwd_falls_back(
    cleanup, tmp_path
) -> None:
    """Steer mode shares the root cause: an idle steer is the next turn, so a
    changed cwd returns options_changed (the queue path closes + resumes).
    #1824: a mid-turn steer does too, like changed options."""
    from untether.runners.claude import steer_into_session

    live, pipe = _install("sid-inj", idle=True)
    live.state.spawn_cwd = tmp_path / "proj-a"
    with capture_logs() as logs:
        out = await steer_into_session(
            "sid-inj", "pwd", command_uuid="u996", cwd=tmp_path / "proj-b"
        )
    assert out == "options_changed"
    assert pipe.sent == []
    assert any(
        e["event"] == "claude.live_session.context_changed" and e["source"] == "steer"
        for e in logs
    )
    out = await steer_into_session(
        "sid-inj", "pwd", command_uuid="u997", cwd=tmp_path / "proj-a"
    )
    assert out == "written_idle"

    live.state.turn_open = True  # busy: only the same folder joins the turn
    out = await steer_into_session(
        "sid-inj", "also", command_uuid="u998", cwd=tmp_path / "proj-b"
    )
    assert out == "options_changed"
    assert len(pipe.sent) == 1
    out = await steer_into_session(
        "sid-inj", "also", command_uuid="u999", cwd=tmp_path / "proj-a"
    )
    assert out == "steered"


# ── #977: the live-session seam keeps Claude's log names and close calls ─────


async def test_inject_live_followup_logs_use_engine_namespace(
    cleanup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every decision ``inject_live_followup`` takes is logged under the
    backend's namespace (``claude.live_session.*``) with the fields it had
    before the seam, and each close reaches Claude with the same arguments."""
    from untether import budget_gate
    from untether.runners.run_options import EngineRunOptions

    closes: list[tuple[str, str, dict[str, Any]]] = []
    injected: list[tuple[str, str, dict[str, Any]]] = []
    inject_result = True

    async def close(sid: str, reason: str, **kwargs: Any) -> bool:
        closes.append((sid, reason, kwargs))
        return True

    async def inject(sid: str, text: str, **kwargs: Any) -> bool:
        injected.append((sid, text, kwargs))
        return inject_result

    async def same(job: ThreadJob) -> EngineRunOptions:
        return EngineRunOptions()

    async def unknown(job: ThreadJob) -> EngineRunOptions:
        raise RuntimeError("no options")

    async def step(**kwargs: Any) -> tuple[bool, list[dict[str, Any]]]:
        with capture_logs() as logs:
            ok = await inject_live_followup(_job("sid-inj"), **kwargs)
        mine = [e for e in logs if e["event"].startswith("claude.live_session.")]
        for event in mine:
            event.pop("exc_info", None)
            # The events stay on this module's logger (no code moved).
            assert event.pop("logger_name") == "untether.live_followup"
        return ok, mine

    job_fields = {"session_id": "sid-inj", "chat_id": 123}

    # No live process, then one that is closing: skipped, at DEBUG.
    assert await step() == (
        False,
        [
            {
                "event": "claude.live_session.inject_skipped",
                "log_level": "debug",
                "session_id": "sid-inj",
                "live": False,
                "closing": False,
            }
        ],
    )
    live, _pipe = _install("sid-inj", idle=True)
    live.state.spawn_run_options = EngineRunOptions()
    live.closing = True
    ok, events = await step()
    assert (ok, events[0]["live"], events[0]["closing"]) == (False, True, True)
    live.closing = False

    monkeypatch.setattr(claude_mod, "close_live_session", close)
    monkeypatch.setattr(claude_mod, "inject_when_idle", inject)
    idle_only = {"notice": True, "only_if_idle": True}

    # #383: a failed plan re-arm closes without a notice.
    live.state.plan_rearm_failed = True
    assert await step(options_for=same) == (
        False,
        [
            {
                "event": "claude.live_session.plan_rearm_failed_closed",
                "log_level": "info",
                "session_id": "sid-inj",
                "closed": True,
            }
        ],
    )
    assert closes.pop() == (
        "sid-inj",
        "plan_rearm_failed",
        {"notice": False, "only_if_idle": True},
    )
    live.state.plan_rearm_failed = False

    # Unresolvable options: nothing is closed or written.
    ok, events = await step(options_for=unknown)
    assert (ok, [(e["event"], e["log_level"]) for e in events]) == (
        False,
        [("claude.live_session.options_resolve_failed", "warning")],
    )

    # Changed options.
    live.state.spawn_run_options = EngineRunOptions(permission_mode="plan")
    assert await step(options_for=same) == (
        False,
        [
            {
                "event": "claude.live_session.options_changed",
                "log_level": "info",
                "session_id": "sid-inj",
                "closed": True,
            }
        ],
    )
    assert closes.pop() == ("sid-inj", "options_changed", idle_only)
    live.state.spawn_run_options = EngineRunOptions()

    # #896: past the daily budget the session is closed, not written to.
    monkeypatch.setattr(budget_gate, "daily_gate", lambda options: object())
    assert await step(options_for=same) == (
        False,
        [
            {
                "event": "claude.live_session.budget_refused",
                "log_level": "info",
                **job_fields,
                "closed": True,
            }
        ],
    )
    assert closes.pop() == ("sid-inj", budget_gate.BUDGET_STOP_REASON, idle_only)
    monkeypatch.setattr(budget_gate, "daily_gate", lambda options: None)
    assert closes == []
    assert injected == []

    # The write itself: refused by the session, then accepted.
    inject_result = False
    assert await step(options_for=same) == (
        False,
        [
            {
                "event": "claude.live_session.inject_unavailable",
                "log_level": "info",
                **job_fields,
                "user_msg_id": 20,
            }
        ],
    )
    inject_result = True
    ok, events = await step(options_for=same)
    (event,) = events
    command_uuid = event.pop("command_uuid")
    assert ok is True
    assert event == {
        "event": "claude.live_session.injected",
        "log_level": "info",
        **job_fields,
        "user_msg_id": 20,
        "source": "scheduler",
    }
    assert [(sid, text) for sid, text, _ in injected] == [("sid-inj", "again")] * 2
    kwargs = dict(injected[-1][2])
    assert callable(kwargs.pop("recheck"))  # #1433: re-checked before the write
    assert kwargs == {"command_uuid": command_uuid}
    assert closes == []


# ── #1275: a queued /continue doesn't wait for the idle timer ───────────────


async def test_1275_queued_continue_closes_the_idle_live_session_at_once(
    cleanup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live QA: a /continue sent during a live /continue run's turn queues
    behind it (every /continue shares one scheduler key). Once that turn
    ends, the queued /continue closes the clean-idle session (``continue``)
    instead of waiting ~60 s for its idle close, then runs. #1931: from another
    chat too, where it isn't refused, and never beside the first."""
    continue_token = ResumeToken(engine="claude", value="", is_continue=True)
    live, _pipe = _install("sid-inj", idle=False)  # A: a turn in progress
    session_closed = anyio.Event()
    closes: list[tuple[str, str]] = []

    async def close(sid: str, reason: str, **_: Any) -> bool:
        closes.append((sid, reason))
        claude_mod._LIVE_SESSIONS.pop(sid, None)  # A's process exits
        session_closed.set()
        return True

    monkeypatch.setattr(claude_mod, "close_live_session", close)
    ran: list[str] = []

    async def run_job(job: ThreadJob) -> None:
        ran.append(job.text)
        if job.text == "first":
            await session_closed.wait()  # A's live run lasts until it closes

    def job(text: str, msg_id: int) -> ThreadJob:
        return ThreadJob(
            chat_id=123 if text == "first" else 456,
            user_msg_id=msg_id,
            text=text,
            resume_token=continue_token,
        )

    async with anyio.create_task_group() as tg:
        sched = ThreadScheduler(
            task_group=tg,
            run_job=run_job,
            inject_job=functools.partial(inject_live_followup, cwd_for=_cwd(None)),
        )
        sched._live_pump_interval_s = 0.01
        await sched.enqueue(job("first", 10))
        await anyio.sleep(0.05)
        await sched.enqueue(job("hi", 11))
        await anyio.sleep(0.1)
        assert ran == ["first"] and closes == []  # busy: queued, not closed
        live.state.turn_open = False  # the turn ends: clean idle
        with anyio.fail_after(2):
            while ran != ["first", "hi"]:
                await anyio.sleep(0.01)
    assert closes == [("sid-inj", "continue")]


# --- #1433: checks re-run just before the write -------------------------------


async def _wait_then_change(live: LiveSession, change: Any) -> dict[str, Any]:
    """Queue a follow-up while a turn runs, ``change()`` the chat's settings,
    then end the turn; returns the injector's result."""
    result: dict[str, Any] = {}

    async def go(inject: Any) -> None:
        result["ok"] = await inject()

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(go, change.inject)
            await anyio.sleep(0.1)
            change()
            live.state.turn_open = False
    return result


async def test_1433_options_changed_while_waiting_close_instead_of_writing(
    cleanup,
) -> None:
    """/planmode on while a follow-up waits for the turn: it must not run in
    the acceptEdits process, it resumes one spawned in plan mode."""
    from untether.runners.run_options import EngineRunOptions

    live, pipe = _install("sid-inj", idle=False)
    live.state.spawn_run_options = EngineRunOptions(permission_mode="acceptEdits")
    closed: list[bool] = []

    async def aclose() -> None:
        closed.append(True)

    pipe.aclose = aclose  # type: ignore[method-assign]
    mode = ["acceptEdits"]

    async def options_for(job: ThreadJob) -> EngineRunOptions:
        return EngineRunOptions(permission_mode=mode[0])

    def change() -> None:
        mode[0] = "plan"

    change.inject = lambda: inject_live_followup(  # type: ignore[attr-defined]
        _job("sid-inj"), options_for=options_for
    )
    result = await _wait_then_change(live, change)
    assert result["ok"] is False
    assert pipe.sent == []
    assert closed == [True]
    assert live.state.live_close_reason == "options_changed"


async def test_1433_cwd_changed_while_waiting_close_instead_of_writing(
    cleanup, tmp_path
) -> None:
    """#996 at write time: /ctx set while the follow-up waits."""
    live, pipe = _install("sid-inj", idle=False)
    live.state.spawn_cwd = tmp_path
    cwd = [tmp_path]

    async def cwd_for(job: ThreadJob):
        return cwd[0]

    def change() -> None:
        cwd[0] = tmp_path / "other"

    change.inject = lambda: inject_live_followup(  # type: ignore[attr-defined]
        _job("sid-inj"), cwd_for=cwd_for
    )
    result = await _wait_then_change(live, change)
    assert result["ok"] is False
    assert pipe.sent == []
    assert live.state.live_close_reason == "options_changed"


async def test_1433_unchanged_settings_still_write_after_the_wait(cleanup) -> None:
    from untether.runners.run_options import EngineRunOptions

    live, pipe = _install("sid-inj", idle=False)
    live.state.spawn_run_options = EngineRunOptions(permission_mode="plan")

    async def options_for(job: ThreadJob) -> EngineRunOptions:
        return EngineRunOptions(permission_mode="plan")

    def change() -> None:
        pass

    change.inject = lambda: inject_live_followup(  # type: ignore[attr-defined]
        _job("sid-inj"), options_for=options_for
    )
    result = await _wait_then_change(live, change)
    assert result["ok"] is True
    assert len(pipe.sent) == 1


async def test_1433_options_change_during_the_cwd_recheck_is_seen(
    cleanup, tmp_path
) -> None:
    """The cwd lookup is a worker-thread hop: a /planmode landing during it
    must still be seen (options are read after the cwd, last before the
    write) — Codex review."""
    from untether.runners.run_options import EngineRunOptions

    live, pipe = _install("sid-inj", idle=True)
    live.state.spawn_run_options = EngineRunOptions(permission_mode="acceptEdits")
    live.state.spawn_cwd = tmp_path
    mode = ["acceptEdits"]
    calls = [0]

    async def options_for(job: ThreadJob) -> EngineRunOptions:
        return EngineRunOptions(permission_mode=mode[0])

    async def cwd_for(job: ThreadJob):
        calls[0] += 1
        if calls[0] == 2:  # the recheck's lookup, under the session lock
            mode[0] = "plan"
        return tmp_path

    with anyio.fail_after(10):
        ok = await inject_live_followup(
            _job("sid-inj"), options_for=options_for, cwd_for=cwd_for
        )
    assert ok is False
    assert pipe.sent == []
    assert live.state.live_close_reason == "options_changed"


# --- #1467: a hot reload of argv-affecting [claude] settings --------------------

_OLD = ("old-settings",)
_NEW = ("new-settings",)


def _closable(pipe: _Pipe) -> list[bool]:
    closed: list[bool] = []

    async def aclose() -> None:
        closed.append(True)

    pipe.aclose = aclose  # type: ignore[method-assign]
    return closed


async def test_1467_reload_closes_idle_session_instead_of_writing(
    cleanup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`[claude] extra_args` (or a permission key) changed since spawn: the
    follow-up must not run in the old process; it resumes a fresh one."""
    live, pipe = _install("sid-inj", idle=True)
    live.state.spawn_settings = _OLD
    closed = _closable(pipe)
    monkeypatch.setattr(claude_mod, "SPAWN_SETTINGS", _NEW)
    with anyio.fail_after(10):
        ok = await inject_live_followup(_job("sid-inj"))
    assert ok is False
    assert pipe.sent == []
    assert closed == [True]
    assert live.state.live_close_reason == "options_changed"


async def test_1467_reload_mid_turn_never_kills_the_running_turn(
    cleanup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reload lands while a turn runs: the turn keeps its process; the
    queued follow-up closes it only once the turn has ended."""
    live, pipe = _install("sid-inj", idle=False)
    live.state.spawn_settings = _OLD
    closed = _closable(pipe)

    def change() -> None:
        monkeypatch.setattr(claude_mod, "SPAWN_SETTINGS", _NEW)
        assert closed == [] and not live.closing  # still mid-turn

    change.inject = lambda: inject_live_followup(_job("sid-inj"))  # type: ignore[attr-defined]
    result = await _wait_then_change(live, change)
    assert result["ok"] is False
    assert pipe.sent == []
    assert closed == [True]
    assert live.state.live_close_reason == "options_changed"


async def test_1467_unchanged_settings_still_write(
    cleanup, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, pipe = _install("sid-inj", idle=True)
    live.state.spawn_settings = _OLD
    monkeypatch.setattr(claude_mod, "SPAWN_SETTINGS", _OLD)
    with anyio.fail_after(10):
        assert await inject_live_followup(_job("sid-inj")) is True
    assert len(pipe.sent) == 1


async def test_1467_idle_steer_after_reload_takes_queue_path(
    cleanup, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, pipe = _install("sid-inj", idle=True)
    live.state.spawn_settings = _OLD
    monkeypatch.setattr(claude_mod, "SPAWN_SETTINGS", _NEW)
    outcome = await claude_mod.steer_into_session("sid-inj", "hi", command_uuid="u1")
    assert outcome == "options_changed"
    assert pipe.sent == []


async def test_1467_mid_turn_steer_after_reload_queues(
    cleanup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1824: a running turn keeps the old settings, so a message sent after
    the reload doesn't join it. The turn itself is never cut short."""
    live, pipe = _install("sid-inj", idle=False)
    live.state.spawn_settings = _OLD
    monkeypatch.setattr(claude_mod, "SPAWN_SETTINGS", _NEW)
    outcome = await claude_mod.steer_into_session("sid-inj", "hi", command_uuid="u1")
    assert outcome == "options_changed"
    assert pipe.sent == [] and not live.closing


def test_1467_build_runner_records_the_settings_a_spawn_uses(tmp_path) -> None:
    base = claude_mod.build_runner({"extra_args": ["--chrome"]}, tmp_path)
    assert claude_mod._spawn_settings(base) == claude_mod.SPAWN_SETTINGS
    for change in (
        {"extra_args": []},
        {"extra_args": ["--chrome"], "allowed_tools": ["Read"]},
        {"extra_args": ["--chrome"], "dangerously_skip_permissions": True},
        {"extra_args": ["--chrome"], "permission_mode": "plan"},
        {"extra_args": ["--chrome"], "model": "opus"},
        {"extra_args": ["--chrome"], "use_api_billing": True},
    ):
        other = claude_mod.build_runner(change, tmp_path)
        assert claude_mod._spawn_settings(other) != claude_mod._spawn_settings(base)
        assert claude_mod._spawn_settings(other) == claude_mod.SPAWN_SETTINGS


async def test_1467_live_process_records_its_settings_and_reload_resumes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end (real ClaudeRunner + fake CLI): the live process records
    the settings it was spawned with; after a reload changes them, a
    follow-up closes it and takes the resume path (no injection)."""
    _watchdog(monkeypatch, post_result_limbo_grace=1.0)
    resumed: list[ThreadJob] = []
    seen: list[Any] = []

    async def run_job(job: ThreadJob) -> None:
        resumed.append(job)

    async def follow_up(sched: ThreadScheduler) -> None:
        with anyio.fail_after(20):
            while True:
                live = claude_mod.get_live_session(SID)
                if live is not None and live.idle:
                    break
                await anyio.sleep(0.02)
        seen.append(live.state.spawn_settings)
        monkeypatch.setattr(claude_mod, "SPAWN_SETTINGS", _NEW)  # the reload
        await sched.enqueue(_job())

    with capture_logs() as logs:
        async with anyio.create_task_group() as tg:
            sched = ThreadScheduler(
                task_group=tg, run_job=run_job, inject_job=inject_live_followup
            )
            tg.start_soon(follow_up, sched)
            tg.start_soon(_drive, "followup")

    assert seen and seen[0] is not None and seen[0] != _NEW
    assert [j.text for j in resumed] == ["again"]
    assert not any(e["event"] == "claude.live_session.injected" for e in logs)
    closes = [
        e
        for e in logs
        if e["event"] == "claude.live_session.stdin_closed"
        and e.get("reason") == "options_changed"
    ]
    assert closes
    assert rb._FOLLOWUP_ANCHORS == {}
    os.environ.pop("FAKE_CLAUDE_SCENARIO", None)


async def test_1591_inject_refused_for_a_session_another_chat_owns(
    cleanup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review: a refused steer queues; the queue path must not write chat
    B's text into A's idle live process, nor close A's session."""
    from untether import live_sessions

    live, pipe = _install("sid-inj", idle=True)
    live_sessions.record_session_owner("claude", "sid-inj", 999, None)
    closes: list[Any] = []

    async def close(*a: Any, **k: Any) -> bool:
        closes.append(a)
        return True

    monkeypatch.setattr(claude_mod, "close_live_session", close)

    async def other_options(_job: ThreadJob) -> object:
        return "different"

    job = _job("sid-inj")  # chat 123
    with capture_logs() as logs:
        ok = await inject_live_followup(job, options_for=other_options)
    assert ok is False
    assert pipe.sent == [] and closes == []
    assert any(
        e["event"] == "claude.live_session.inject_refused_other_chat" for e in logs
    )


@pytest.mark.parametrize(
    ("frames", "cut"),
    [
        (["a", "b", "assistant"], {"a", "b"}),  # #1173: they share a turn
        (["a", "assistant", "result", "b"], {"a"}),
        (["assistant", "result", "a"], set()),  # a wake turn before it
        (["a", "agent"], set()),  # a subagent of earlier work
    ],
)
async def test_1923_which_followups_claude_had_begun_on(
    frames: list[str], cut: set[str]
) -> None:
    from untether.runners.claude import ClaudeRunner
    from untether.utils.streams import LineReader

    rows: dict[str, dict[str, Any]] = {
        "assistant": {"type": "assistant"},
        "agent": {"type": "assistant", "parent_tool_use_id": "toolu_1"},
        "result": {"type": "result"},
    }
    send, receive = anyio.create_memory_object_stream[bytes](9)
    for name in frames:
        started = {
            "type": "command_lifecycle",
            "state": "started",
            "command_uuid": name,
        }
        send.send_nowait(json.dumps(rows.get(name, started)).encode() + b"\n")
    send.send_nowait(b'{"cut off')
    send.close()
    state = claude_mod.ClaudeStreamState()
    async with await anyio.open_process(["true"]) as proc:
        await ClaudeRunner()._note_cut_followups(proc, LineReader(receive), state)
    assert state.cut_followups == cut
