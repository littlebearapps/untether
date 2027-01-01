"""#776: bridge-side behaviour for live Claude sessions."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import anyio
import pytest

from tests.telegram_fakes import FakeTransport
from tests.test_exec_bridge import (
    _FakeClock,
    _KeyboardPresenter,
    _make_edits,
    _make_engine_state,
    _make_stream,
)

pytestmark = pytest.mark.anyio


async def test_stall_monitor_no_autocancel_or_warning_while_live_idle() -> None:
    """A live session idling between turns (holding for a background task)
    emits task/command_lifecycle lines, so last_event_type is not "result",
    and its ring buffer stays frozen for minutes. Neither may trip a stall
    warning, frozen-ring escalation or the max_warnings auto-cancel."""
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 10.0
    edits._stall_repeat_seconds = 0.0  # every tick may warn
    edits._STALL_MAX_WARNINGS = 2
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event
    edits.stream = _make_stream(
        last_event_type="system",
        engine_state=_make_engine_state(
            result_received_at=None,
            live_mode=True,
            completed_turns=1,
            turn_open=False,
        ),
    )

    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            for step in range(1, 30):
                clock.set(100.0 + step * 700.0)  # far past the 660 s limbo mark
                await anyio.sleep(0.02)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)

    assert not cancel_event.is_set()
    assert edits._frozen_ring_count == 0
    stall_msgs = [c for c in transport.send_calls if "min" in c["message"].text]
    assert stall_msgs == []


@pytest.mark.parametrize("run_level", [True, False])
async def test_live_idle_hold_with_children_is_silent_and_not_peak_idle(
    run_level: bool,
) -> None:
    """#787: a live session held between turns — result delivered, several
    short wake turns done, only a pending ScheduleWakeup keeping it open,
    its MCP servers showing up as 8 CPU-ticking children — must not emit a
    "⏳ Waiting for child processes … /cancel to stop" warning, must not log
    ``progress_edits.stall_detected`` or count a stall warning, and must not
    report the hold as ``peak_idle`` (it goes to ``peak_live_idle`` instead)."""
    from unittest.mock import patch

    from structlog.testing import capture_logs

    from untether.utils.proc_diag import ProcessDiag

    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    edits.run_level = run_level
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_SUBAGENT = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 10.0
    edits._stall_repeat_seconds = 0.0
    edits.pid = 4242
    edits.event_seq = 123
    cancel_event = anyio.Event()
    edits.cancel_event = cancel_event
    edits.stream = _make_stream(
        last_event_type="user",
        engine_state=_make_engine_state(
            live_mode=True,
            completed_turns=6,
            turn_open=False,
            live_wakeups={"wk1": 0.0},
        ),
    )
    ticks = {"n": 0}

    def busy_children(pid: int) -> ProcessDiag:
        ticks["n"] += 1
        n = ticks["n"]
        return ProcessDiag(
            pid=pid,
            alive=True,
            state="S",
            cpu_utime=1000,
            cpu_stime=200,
            child_pids=[5001 + i for i in range(8)],
            tree_cpu_utime=3000 + n * 50,
            tree_cpu_stime=600 + n * 10,
        )

    with (
        patch("untether.utils.proc_diag.collect_proc_diag", side_effect=busy_children),
        capture_logs() as logs,
    ):
        async with anyio.create_task_group() as tg:

            async def drive() -> None:
                for step in range(1, 20):
                    clock.set(100.0 + step * 120.0)  # a 38-minute hold
                    await anyio.sleep(0.02)
                edits.signal_send.close()

            tg.start_soon(edits.run)
            tg.start_soon(drive)

    assert not cancel_event.is_set()
    stall_msgs = [c for c in transport.send_calls if "min" in c["message"].text]
    assert stall_msgs == []
    for noisy in (
        "progress_edits.stall_detected",
        "progress_edits.stall_threshold_selected",
    ):
        assert [e for e in logs if e.get("event") == noisy] == []
    suppressed = [
        e for e in logs if e.get("event") == "progress_edits.stall_live_idle_suppressed"
    ]
    assert len(suppressed) == 1  # once per live-idle episode, not per tick
    assert edits._total_stall_warn_count == 0
    assert edits._peak_idle == 0.0
    assert edits._peak_live_idle > 1000.0


async def test_live_turn_active_is_not_post_result_idle() -> None:
    transport = FakeTransport()
    edits = _make_edits(transport, _KeyboardPresenter(), clock=_FakeClock(start=0.0))
    edits.stream = _make_stream(
        last_event_type="assistant",
        engine_state=_make_engine_state(
            live_mode=True, completed_turns=1, turn_open=True
        ),
    )
    assert edits._is_live_session_idle() is False
    assert edits._is_post_result_idle() is False


# ── #811: peak_live_idle_seconds measures gaps between turns ───────────────


def _live_run_level_edits(
    transport: FakeTransport, clock: _FakeClock, *, turn_open: bool = False
):
    edits = _make_edits(transport, _KeyboardPresenter(), clock=clock)
    edits.run_level = True
    edits._stall_check_interval = 0.01
    edits._STALL_THRESHOLD_SECONDS = 0.05
    edits._STALL_THRESHOLD_TOOL = 0.05
    edits._STALL_THRESHOLD_SUBAGENT = 0.05
    edits._STALL_THRESHOLD_APPROVAL = 10.0
    edits._stall_repeat_seconds = 0.0
    edits._STALL_MAX_WARNINGS = 2
    edits.cancel_event = anyio.Event()
    edits.stream = _make_stream(
        last_event_type="system",
        engine_state=_make_engine_state(
            result_received_at=None,
            live_mode=True,
            completed_turns=1,
            turn_open=turn_open,
        ),
    )
    return edits


async def _drive_live_timeline(edits, clock: _FakeClock, steps: list) -> None:
    """Run the stall monitor over ``steps``: a float sets the fake clock and
    yields for a few monitor ticks; a str is a turn boundary phase."""
    async with anyio.create_task_group() as tg:

        async def drive() -> None:
            for step in steps:
                if isinstance(step, str):
                    edits.note_turn_boundary(step)
                else:
                    clock.set(step)
                await anyio.sleep(0.03)
            edits.signal_send.close()

        tg.start_soon(edits.run)
        tg.start_soon(drive)


async def test_811_peak_live_idle_excludes_followup_turn_time() -> None:
    """60 s idle, a 900 s follow-up turn, 60 s idle → peak ≈ 60, not ≥ 900."""
    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _live_run_level_edits(transport, clock)

    await _drive_live_timeline(
        edits,
        clock,
        [160.0, "started", 600.0, 1060.0, "completed", 1120.0],
    )

    assert 59.0 <= edits._peak_live_idle <= 61.0
    assert edits._peak_idle == 0.0
    assert edits._turn_active is False
    assert edits._live_idle_baseline == 1060.0


async def test_811_peak_live_idle_is_max_gap_across_turns() -> None:
    """Idle gaps of 45 / 61 / 30 s between turns → the peak is 61."""
    transport = FakeTransport()
    clock = _FakeClock(start=0.0)
    edits = _live_run_level_edits(transport, clock)

    await _drive_live_timeline(
        edits,
        clock,
        [
            45.0,
            "started",
            345.0,
            "completed",
            406.0,
            "started",
            1006.0,
            "completed",
            1036.0,
        ],
    )

    assert 60.0 <= edits._peak_live_idle <= 61.5


async def test_811_stall_suppression_unchanged_during_turn() -> None:
    """Regression: run-level edits still stand down while a turn is open —
    no stall warning, no auto-cancel — and a turn accrues no live-idle."""
    from structlog.testing import capture_logs

    transport = FakeTransport()
    clock = _FakeClock(start=100.0)
    edits = _live_run_level_edits(transport, clock, turn_open=True)
    edits.note_turn_boundary("started")

    with capture_logs() as logs:
        await _drive_live_timeline(
            edits, clock, [100.0 + step * 700.0 for step in range(1, 10)]
        )

    assert edits._is_live_session_idle() is True
    assert edits.cancel_event is not None and not edits.cancel_event.is_set()
    assert [c for c in transport.send_calls if "min" in c["message"].text] == []
    assert [e for e in logs if e.get("event") == "progress_edits.stall_detected"] == []
    assert edits._total_stall_warn_count == 0
    assert edits._peak_live_idle == 0.0
    assert edits._peak_idle == 0.0


async def test_811_run_runner_with_cancel_feeds_turn_boundaries() -> None:
    """The bridge feeds each TurnEvent phase to the run-level edits."""
    from untether.model import ResumeToken as _RT
    from untether.runner_bridge import run_runner_with_cancel
    from untether.runners.mock import Emit as _Emit
    from untether.runners.mock import Return as _Return
    from untether.runners.mock import ScriptRunner as _ScriptRunner

    token = _RT(engine="claude", value="sess-811")
    clock = _FakeClock(start=50.0)
    edits = _make_edits(FakeTransport(), _KeyboardPresenter(), clock=clock)
    runner = _ScriptRunner(
        [
            _Emit(TurnEvent(engine="claude", phase="started", turn=2)),
            _Emit(TurnEvent(engine="claude", phase="completed", turn=2)),
            _Emit(TurnEvent(engine="claude", phase="started", turn=3)),
            _Return(answer="ok"),
        ],
        engine="claude",
        resume_value=token.value,
    )
    with anyio.fail_after(5):
        await run_runner_with_cancel(
            runner,
            prompt="go",
            resume_token=None,
            edits=edits,
            running_task=None,
            on_thread_known=None,
        )

    assert edits._live_idle_baseline == 50.0
    assert edits._turn_active is True  # turn 3 never closed


async def test_1591_run_records_the_owning_chat() -> None:
    """A run's StartedEvent records its chat as the session's owner, which
    the steer path checks."""
    from untether import live_sessions
    from untether.runner_bridge import run_runner_with_cancel
    from untether.runners.mock import Return as _Return
    from untether.runners.mock import ScriptRunner as _ScriptRunner

    edits = _make_edits(FakeTransport(), _KeyboardPresenter(), clock=_FakeClock())
    runner = _ScriptRunner(
        [_Return(answer="ok")], engine="claude", resume_value="sess-1591"
    )
    with anyio.fail_after(5):
        await run_runner_with_cancel(
            runner,
            prompt="go",
            resume_token=None,
            edits=edits,
            running_task=None,
            on_thread_known=None,
            channel_id=777,
        )
    assert live_sessions._SESSION_OWNER[("claude", "sess-1591")][:2] == (777, None)


# ── FollowupTurnRouter (phase 04) ───────────────────────────────────────────

from untether import runner_bridge as rb  # noqa: E402
from untether.model import Action, ActionEvent, TurnEvent  # noqa: E402
from untether.progress import ProgressTracker  # noqa: E402
from untether.transport import MessageRef  # noqa: E402

USER_REF = MessageRef(channel_id=1, message_id=10)


class _Recorder:
    def __init__(self) -> None:
        self.created: list[int] = []
        self.closed: list[int] = []
        self.discarded: list[int] = []
        self.delivered: list[tuple[int, bool, str, str | None, bool, int]] = []

    async def create(self, ctx: rb._TurnCtx) -> None:
        self.created.append(ctx.turn)

        class _Edits:
            def __init__(self) -> None:
                self.events: list = []

            async def on_event(self, evt) -> None:
                self.events.append(evt)

        ctx.edits = _Edits()  # type: ignore[assignment]
        ctx.progress_ref = MessageRef(channel_id=1, message_id=100 + ctx.turn)

    async def close(self, ctx: rb._TurnCtx) -> None:
        self.closed.append(ctx.turn)

    async def discard(self, ctx: rb._TurnCtx) -> None:
        # #1015: only a turn whose progress message exists has one to delete.
        if ctx.edits is not None:
            self.discarded.append(ctx.turn)

    async def deliver(self, completed, ctx: rb._TurnCtx) -> None:
        ctx.delivery["sent"] = True
        self.delivered.append(
            (
                ctx.turn,
                completed.ok,
                completed.answer,
                ctx.header,
                ctx.notify,
                ctx.reply_to.message_id,
            )
        )


def _router(
    rec: _Recorder,
    anchors: dict[str, tuple[MessageRef, MessageRef | None]] | None = None,
):
    return rb.FollowupTurnRouter(
        new_tracker=lambda: ProgressTracker(engine="claude"),
        create_progress=rec.create,
        close_progress=rec.close,
        deliver=rec.deliver,
        default_reply_to=USER_REF,
        followup_notify=False,
        anchor_for=(anchors or {}).get,
        discard_progress=rec.discard,
    )


def _turn(phase: str, turn: int = 2, reason: str = "task_finished", **kw):
    return TurnEvent(engine="claude", phase=phase, turn=turn, reason=reason, **kw)


def _action() -> ActionEvent:
    return ActionEvent(
        engine="claude",
        action=Action(id="toolu_1", kind="command", title="ls"),
        phase="started",
    )


async def test_router_creates_progress_on_first_action_and_routes_events() -> None:
    """Approvals raised inside a wake turn are ActionEvents: the first one
    forces the turn's progress message into existence, so the keyboard has
    somewhere to render."""
    rec = _Recorder()
    router = _router(rec)
    await router.on_turn(_turn("started", detail={"tasks": ["build"]}))
    assert rec.created == []
    await router.on_event(_action())
    assert rec.created == [2]
    assert router.current is not None and len(router.current.edits.events) == 1
    await router.on_turn(_turn("completed", ok=True, answer="done"))
    assert rec.delivered == [
        (2, True, "done", "\N{BELL} Background task finished — build", True, 10)
    ]
    assert rec.closed == [2]
    assert router.active is False


async def test_router_retro_attributed_turn_gets_the_task_header() -> None:
    """#785: a wake turn that opened ``unknown`` and completed attributed to
    the task that ended during it is delivered with that task's header."""
    rec = _Recorder()
    router = _router(rec)
    await router.on_turn(_turn("started", reason="unknown"))
    assert router.current is not None
    assert router.current.header == "\N{BELL} Claude continued"
    await router.on_turn(
        _turn(
            "completed",
            reason="task_finished",
            ok=True,
            answer="report",
            detail={"tasks": ["Stale sweep: Trello"], "retro_attributed": True},
        )
    )
    assert rec.delivered == [
        (
            2,
            True,
            "report",
            "\N{BELL} Background task finished — Stale sweep: Trello",
            True,
            10,
        )
    ]


async def test_router_already_announced_turn_is_not_pushed() -> None:
    """#785: the second wake turn for one background-task finish arrives
    without a push (still delivered, with its header)."""
    rec = _Recorder()
    router = _router(rec)
    detail = {"tasks": ["Stale sweep: Trello"], "already_announced": True}
    await router.on_turn(_turn("started", detail=detail))
    await router.on_turn(_turn("completed", ok=True, answer="again", detail=detail))
    _turn_no, _ok, _answer, header, notify, _reply = rec.delivered[0]
    assert header == "\N{BELL} Background task finished — Stale sweep: Trello"
    assert notify is False


async def test_825_router_reheads_task_finished_turn_with_late_tasks() -> None:
    """#825: a wake turn that opened as an already-announced repeat for task
    A, during which task B finished, is delivered naming both — and pushed,
    because B's finish is news. Its reply anchor is kept."""
    rec = _Recorder()
    router = _router(rec)
    opened = {"tasks": ["job A"], "task_ids": ["a1"], "already_announced": True}
    await router.on_turn(_turn("started", detail=opened))
    assert router.current is not None and router.current.notify is False
    reply_before = router.current.reply_to
    await router.on_turn(
        _turn(
            "completed",
            ok=True,
            answer="both done",
            detail={
                "tasks": ["job A", "job B"],
                "task_ids": ["a1", "a2"],
                "late_tasks": ["job B"],
            },
        )
    )
    _turn_no, _ok, _answer, header, notify, reply = rec.delivered[0]
    assert header == (
        "\N{BELL} 2 background tasks finished \N{EM DASH} job A \N{MIDDLE DOT} job B"
    )
    assert notify is True
    assert reply == reply_before.message_id


async def test_825_router_keeps_header_without_late_tasks() -> None:
    rec = _Recorder()
    router = _router(rec)
    detail = {"tasks": ["job A"], "task_ids": ["a1"]}
    await router.on_turn(_turn("started", detail=detail))
    await router.on_turn(
        _turn(
            "completed",
            ok=True,
            answer="done",
            detail={"tasks": ["job A", "job B"], "task_ids": ["a1", "a2"]},
        )
    )
    assert rec.delivered[0][3] == "\N{BELL} Background task finished \N{EM DASH} job A"


@pytest.mark.parametrize(
    ("answer", "actions", "expected"),
    [
        ("B's report: " + "findings. " * 40, 0, "long_answer"),
        ("checked B", 1, "tools"),
        ("B finished (again).", 0, "fold"),  # the accepted #785 trade-off
    ],
)
def test_825_turn_after_late_attribution_is_delivered_when_substantive(
    answer: str, actions: int, expected: str
) -> None:
    """#825 review: B was named in A's turn, so B's own CLI turn arrives
    ``already_announced``. A substantive B turn still breaks out as its own
    message; only a short restatement folds into the status message."""
    from untether.background_status import wake_fold_decision

    assert (
        wake_fold_decision(
            reason="task_finished",
            ok=True,
            answer=answer,
            substantive_actions=actions,
            already_announced=True,
            live_tasks_remaining=0,
            batch_announced=True,
        )
        == expected
    )


async def test_router_completed_without_detail_keeps_open_header() -> None:
    rec = _Recorder()
    router = _router(rec)
    await router.on_turn(_turn("started", detail={"tasks": ["build"]}))
    await router.on_turn(_turn("completed", ok=True, answer="done"))
    assert rec.delivered[0][3] == "\N{BELL} Background task finished — build"


async def test_router_short_turn_without_actions_never_creates_progress() -> None:
    rec = _Recorder()
    router = _router(rec)
    await router.on_turn(_turn("started", reason="monitor_event"))
    await router.on_turn(
        _turn("completed", reason="monitor_event", ok=True, answer="t")
    )
    assert rec.created == []
    assert rec.delivered[0][4] is False  # Monitor ticks are silent


async def test_router_lazy_progress_after_delay(monkeypatch) -> None:
    monkeypatch.setattr(rb, "_TURN_LAZY_PROGRESS_S", 0.05)
    rec = _Recorder()
    router = _router(rec)
    async with anyio.create_task_group() as tg:
        router.bind_task_group(tg)
        await router.on_turn(_turn("started"))
        await anyio.sleep(0.2)
        assert rec.created == [2]
        await router.on_turn(_turn("completed", ok=True, answer="x"))


async def test_router_interrupted_turn_delivers_error_on_aclose() -> None:
    rec = _Recorder()
    router = _router(rec)
    await router.on_turn(_turn("started"))
    await router.on_event(_action())
    await router.aclose()
    assert len(rec.delivered) == 1
    turn, ok, _answer, _header, _notify, _reply = rec.delivered[0]
    assert (turn, ok) == (2, False)
    assert rec.closed == [2]


class _CancelRecorder(_Recorder):
    def __init__(self) -> None:
        super().__init__()
        self.cancelled: list[int] = []

    async def deliver_cancelled(self, ctx: rb._TurnCtx) -> None:
        ctx.delivery["sent"] = True
        self.cancelled.append(ctx.turn)


def _cancel_router(rec: _CancelRecorder):
    return rb.FollowupTurnRouter(
        new_tracker=lambda: ProgressTracker(engine="claude"),
        create_progress=rec.create,
        close_progress=rec.close,
        deliver=rec.deliver,
        default_reply_to=USER_REF,
        followup_notify=False,
        anchor_for={}.get,
        deliver_cancelled=rec.deliver_cancelled,
    )


async def test_806_router_cancelled_turn_renders_cancelled_on_aclose() -> None:
    """#806: /cancel of an in-flight follow-up turn renders as cancelled —
    no "the session ended before this turn finished" error final."""
    from structlog.testing import capture_logs

    rec = _CancelRecorder()
    router = _cancel_router(rec)
    await router.on_turn(_turn("started", reason="followup"))
    await router.on_event(_action())
    with capture_logs() as logs:
        await router.aclose("cancel")
    assert rec.cancelled == [2]
    assert rec.delivered == []
    assert rec.closed == [2]
    assert router.active is False
    events = [e for e in logs if e["event"].startswith("live_turn.")]
    assert [(e["event"], e["turn"], e["reason"]) for e in events] == [
        ("live_turn.cancelled", 2, "cancel")
    ]


async def test_806_router_new_reason_renders_cancelled() -> None:
    """/new cancels through the same ``cancel_requested`` event as /cancel,
    so the bridge's close reason for it is "cancel" too — and renders the
    in-flight turn as cancelled."""
    from untether.telegram.commands.topics import _cancel_chat_tasks

    task = rb.RunningTask()
    assert _cancel_chat_tasks(1, {USER_REF: task}) == 1
    assert task.cancel_requested.is_set()

    rec = _CancelRecorder()
    router = _cancel_router(rec)
    await router.on_turn(_turn("started", reason="task_finished"))
    await router.aclose("cancel")
    assert rec.cancelled == [2]
    assert rec.delivered == []


@pytest.mark.parametrize("reason", [None, "abs_cap", "error", "idle_no_tasks"])
async def test_806_abs_cap_mid_turn_still_renders_error(reason: str | None) -> None:
    """Genuine process loss (abs_cap, a crash, a close the lifecycle made
    itself) keeps the error final."""
    rec = _CancelRecorder()
    router = _cancel_router(rec)
    await router.on_turn(_turn("started", reason="followup"))
    await router.on_event(_action())
    await router.aclose(reason)
    assert rec.cancelled == []
    assert [(d[0], d[1]) for d in rec.delivered] == [(2, False)]
    assert rec.closed == [2]


async def test_1791_codexs_own_turn_names_codex_and_replies_to_the_latest_turn() -> (
    None
):
    """Codex app-server frames: a follow-up sets a goal, then Codex starts the
    next turn itself. It isn't "Claude continued", nor a reply to the run's
    first message."""
    from tests.test_codex_app_server_runner import (
        THREAD,
        _app_state,
        _bare_runner,
        _translate,
    )

    runner = _bare_runner()
    state = _app_state(runner)
    state.live_mode = True
    state.completed_turns = 2  # the first turn and the follow-up below
    anchor = MessageRef(channel_id=1, message_id=55)
    rec = _Recorder()
    router = _router(rec, anchors={"cmd-1": (anchor, None)})
    for phase, kw in (("started", {}), ("completed", {"ok": True, "answer": "ONE"})):
        await router.on_turn(
            TurnEvent(
                engine="codex",
                phase=phase,
                turn=2,
                reason="followup",
                command_uuid="cmd-1",
                **kw,
            )
        )
    for method, status in (
        ("turn/started", "inProgress"),
        ("turn/completed", "completed"),
    ):
        turn = {"id": "turn-g", "status": status, "items": []}
        params = {"threadId": THREAD, "turn": turn}
        for evt in _translate(runner, state, method, params):
            await router.on_turn(evt)
    turn_no, ok, _, header, notify, reply = rec.delivered[1]
    assert (turn_no, ok, notify, reply) == (3, True, True, 55)
    assert header == "\N{BELL} Codex continued"
    assert router.last_reply_to == anchor


async def test_router_followup_turn_anchors_to_its_message() -> None:
    rec = _Recorder()
    anchor = MessageRef(channel_id=1, message_id=55)
    router = _router(rec, anchors={"cmd-1": (anchor, None)})
    await router.on_turn(_turn("started", reason="followup", command_uuid="cmd-1"))
    await router.on_turn(
        _turn("completed", reason="followup", command_uuid="cmd-1", ok=True, answer="a")
    )
    turn, ok, answer, header, notify, reply = rec.delivered[0]
    assert header is None and reply == 55 and notify is False


@pytest.mark.parametrize(
    ("reason", "detail", "expected"),
    [
        ("scheduled_wakeup", {}, "\N{ALARM CLOCK} Scheduled wake-up"),
        (
            "monitor_event",
            {"tasks": ["deploy log"]},
            "\N{SATELLITE ANTENNA} Monitor — deploy log",
        ),
        ("monitor_event", {}, "\N{SATELLITE ANTENNA} Monitor"),
        ("unknown", {}, "\N{BELL} Claude continued"),
        (
            "task_finished",
            {"tasks": ["a", "b"]},
            "\N{BELL} 2 background tasks finished \N{EM DASH} a \N{MIDDLE DOT} b",
        ),
        (
            # #825: first three names, then a count of the rest.
            "task_finished",
            {"tasks": ["a", "b", "c", "d", "e"]},
            "\N{BELL} 5 background tasks finished \N{EM DASH} a \N{MIDDLE DOT} b"
            " \N{MIDDLE DOT} c (+2 more)",
        ),
        (
            # #825: each name is cut to 40 characters.
            "task_finished",
            {"tasks": ["x" * 60, "job B"]},
            "\N{BELL} 2 background tasks finished \N{EM DASH} "
            + "x" * 39
            + "\N{HORIZONTAL ELLIPSIS} \N{MIDDLE DOT} job B",
        ),
        (
            # #892: a continued agent's mark survives the name cut.
            "task_finished",
            {"tasks": ["x" * 60 + " (continued)", "job B"]},
            "\N{BELL} 2 background tasks finished \N{EM DASH} "
            + "x" * 39
            + "\N{HORIZONTAL ELLIPSIS} (continued) \N{MIDDLE DOT} job B",
        ),
        (
            "task_finished",
            {"tasks": ["y" * 90 + " (continued)"]},
            "\N{BELL} Background task finished \N{EM DASH} "
            + "y" * 80
            + " (continued)",
        ),
        ("followup", {}, None),
    ],
)
def test_turn_headers(reason: str, detail: dict, expected: str | None) -> None:
    assert rb._turn_header(_turn("started", reason=reason, detail=detail)) == expected


@pytest.mark.parametrize(
    ("reason", "tasks", "expected"),
    [
        # #829: no closing text promises "reply to continue" any more — the
        # "closed" follow-up says whether the session continues.
        (
            "cancel",
            ["a"],
            "\N{BLACK SQUARE FOR STOP} Stopping 1 background task: a.",
        ),
        (
            "drain",
            ["a", "b"],
            "\N{HOURGLASS WITH FLOWING SAND} Untether is restarting — stopping 2 background tasks: a, b.",
        ),
        (
            "max_hold",
            ["a"],
            "\N{HOURGLASS WITH FLOWING SAND} Closing session — 1 background task still running at the background hold limit: a. Stopping it.",
        ),
        (
            "abs_cap",
            ["a", "b"],
            "\N{HOURGLASS WITH FLOWING SAND} Closing session — 2 background tasks still running at the session time limit: a, b. Stopping them.",
        ),
    ],
)
def test_live_closing_notice_wording(
    reason: str, tasks: list[str], expected: str
) -> None:
    assert rb._live_closing_notice(reason, tasks) == expected


@pytest.mark.parametrize(
    ("tasks", "max_hold_s", "rearm", "expected"),
    [
        (
            ["A", "B"],
            1800.0,
            True,
            "\N{HOURGLASS WITH FLOWING SAND} Closing session — 2 background tasks still running with no progress for 30 min: A, B. Stopping them.",
        ),
        (
            ["A"],
            60.0,
            True,
            "\N{HOURGLASS WITH FLOWING SAND} Closing session — 1 background task still running with no progress for 1 min: A. Stopping it.",
        ),
        (
            ["A"],
            45.0,
            True,
            "\N{HOURGLASS WITH FLOWING SAND} Closing session — 1 background task still running with no progress for 45 s: A. Stopping it.",
        ),
        (
            ["A"],
            1800.0,
            False,  # kill switch: the hold counted from the turn, not activity
            "\N{HOURGLASS WITH FLOWING SAND} Closing session — 1 background task still running at the background hold limit: A. Stopping it.",
        ),
    ],
)
def test_829_max_hold_notice_names_the_quiet_time(
    tasks: list[str], max_hold_s: float, rearm: bool, expected: str
) -> None:
    text = rb._live_closing_notice(
        "max_hold", tasks, max_hold_s=max_hold_s, rearm_on_progress=rearm
    )
    assert text == expected
    assert "reply to continue" not in text.lower()


@pytest.mark.parametrize(
    ("max_s", "span"),
    [(14400.0, "4 h"), (43200.0, "12 h"), (5400.0, "1.5 h"), (600.0, "10 min")],
)
def test_887_abs_cap_mid_turn_notice_needs_no_background_task(
    max_s: float, span: str
) -> None:
    """#887: a turn cut short at the session time limit is announced even
    when there is no background task to name."""
    text = rb._live_closing_notice("abs_cap", [], mid_turn=True, max_s=max_s)
    assert text == (
        "\N{HOURGLASS WITH FLOWING SAND} Closing session — it reached the session "
        f"time limit ({span}) and the turn in progress didn't finish in time. "
        "Stopping it."
    )
    assert "/new" not in text


def test_887_abs_cap_notice_with_tasks_is_unchanged() -> None:
    assert rb._live_closing_notice(
        "abs_cap", ["a"], mid_turn=True, max_s=14400.0
    ) == rb._live_closing_notice("abs_cap", ["a"])


_EDE = "Claude Code run failed (error_during_execution)\nsession: 0202db2b"


def test_887_abs_cap_close_never_gets_the_archive_hint() -> None:
    """#887: the run failed because Untether closed the session at its time
    limit — the hint says so and never suggests /new."""
    hint = rb._run_error_hint(
        _EDE + " \N{MIDDLE DOT} resumed \N{MIDDLE DOT} turns: 50",
        usage={"num_turns": 50},
        close_reason="abs_cap",
    )
    assert hint is not None
    assert "time limit" in hint and "live_session_max_s" in hint
    assert "did not archive or expire" in hint
    assert "could not be loaded" not in hint and "/new" not in hint
    # ...whatever the error text was (the CLI may die without a result).
    assert (
        rb._run_error_hint(
            "claude finished without a result event", usage=None, close_reason="abs_cap"
        )
        == hint
    )


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        ({"num_turns": 50}, False),  # the session loaded and ran: not archived
        ({"num_turns": 1}, False),
        ({"num_turns": 0}, True),  # #228: a resume that never started
        ({}, True),  # no turn count reported: keep the hint
        (None, True),
    ],
)
def test_887_archive_hint_only_for_a_run_with_no_turns(
    usage: dict | None, expected: bool
) -> None:
    hint = rb._run_error_hint(_EDE, usage=usage, close_reason=None)
    assert (hint is not None and "could not be loaded" in hint) is expected


def test_887_other_hints_are_untouched() -> None:
    from untether.error_hints import get_error_hint

    for raw in ("rate limit exceeded", "something with no hint at all"):
        assert rb._run_error_hint(
            raw, usage={"num_turns": 9}, close_reason="max_hold"
        ) == get_error_hint(raw)


def test_829_closed_notice_wording() -> None:
    assert rb._live_closed_notice(False) == (
        "\N{LEFTWARDS ARROW WITH HOOK}\N{VARIATION SELECTOR-16} Reply to "
        "continue in the same session."
    )
    warning = rb._live_closed_notice(True)
    assert warning.startswith("\N{WARNING SIGN}")
    assert "fresh session" in warning and "Partial work" in warning
    # #1894: /new has left that session.
    for quarantined in (True, False):
        assert rb._live_closed_notice(quarantined, "new") == "⏹ Stopped."


async def test_router_tracks_last_reply_anchor_for_notices() -> None:
    rec = _Recorder()
    anchor = MessageRef(channel_id=1, message_id=77)
    router = _router(rec, anchors={"cmd-9": (anchor, None)})
    assert router.last_reply_to == USER_REF
    await router.on_turn(_turn("started", reason="followup", command_uuid="cmd-9"))
    assert router.last_reply_to == anchor


async def test_router_creates_progress_once_under_concurrent_requests(
    monkeypatch,
) -> None:
    """Review finding: the lazy timer and the first action could both create
    a progress message (the first orphaned, its alias leaked)."""
    monkeypatch.setattr(rb, "_TURN_LAZY_PROGRESS_S", 0.0)
    rec = _Recorder()
    real_create = rec.create

    async def slow_create(ctx):
        await anyio.sleep(0.05)  # a send in flight
        await real_create(ctx)

    rec.create = slow_create  # type: ignore[method-assign]
    router = rb.FollowupTurnRouter(
        new_tracker=lambda: ProgressTracker(engine="claude"),
        create_progress=slow_create,
        close_progress=rec.close,
        deliver=rec.deliver,
        default_reply_to=USER_REF,
        followup_notify=False,
    )
    async with anyio.create_task_group() as tg:
        router.bind_task_group(tg)
        await router.on_turn(_turn("started"))
        await anyio.sleep(0.01)  # lazy task now mid-create
        await router.on_event(_action())
        await router.on_turn(_turn("completed", ok=True, answer="x"))
    assert rec.created == [2]
    assert len(rec.delivered) == 1


def test_run_level_edits_stand_down_during_followup_turns() -> None:
    """Review finding: the run's own stall monitor saw a wake turn as a stall
    (it no longer receives the turn's events) and could auto-cancel it."""
    transport = FakeTransport()
    edits = _make_edits(transport, _KeyboardPresenter(), clock=_FakeClock(start=0.0))
    edits.stream = _make_stream(
        last_event_type="assistant",
        engine_state=_make_engine_state(
            live_mode=True, completed_turns=1, turn_open=True
        ),
    )
    assert edits._is_live_session_idle() is False  # a turn's own edits
    edits.run_level = True
    assert edits._is_live_session_idle() is True  # the run's edits stand down


# ── #798: "✓ turn complete" on live follow-up / wake turn finals ────────────
#
# Driven through the real handle_message → FollowupTurnRouter → _deliver_final
# path: ScriptRunner's TurnEvents reach the router exactly like a live
# ClaudeRunner's do.

from untether.markdown import (  # noqa: E402, starts_with_pictograph
    MarkdownPresenter,
    starts_with_pictograph,
)
from untether.model import (  # noqa: E402
    TURN_COMPLETE_MARKER,
    CompletedEvent,
    ResumeToken,
    StartedEvent,
)
from untether.runner_bridge import (  # noqa: E402
    ExecBridgeConfig,
    IncomingMessage,
    handle_message,
)
from untether.runners.mock import (  # noqa: E402
    Advance,
    Emit,
    Return,
    ScriptRunner,
    Sleep,
)
from untether.runners.run_options import (  # noqa: E402
    EngineRunOptions,
    apply_run_options,
)

_TOKEN = ResumeToken(engine="claude", value="sess-798")


async def _run_with_turn(
    *turn_steps: Emit,
    end_mid_turn: bool = False,
    transport: FakeTransport | None = None,
    presenter: object = None,
) -> tuple[FakeTransport, MessageRef]:
    """A run whose first result carried the #333 marker (as the Claude runner
    sends it), then one live turn. ``end_mid_turn``: the run's result comes
    first (the real live order) and the stream ends with the turn still open.
    Returns the transport and the run's own progress ref."""
    first = CompletedEvent(engine="claude", resume=_TOKEN, ok=True, answer="FIRST")
    transport = transport if transport is not None else FakeTransport()
    runner = ScriptRunner(
        [
            Emit(StartedEvent(engine="claude", resume=_TOKEN, meta={"model": "opus"})),
            Emit(
                StartedEvent(
                    engine="claude",
                    resume=_TOKEN,
                    meta={"complete": TURN_COMPLETE_MARKER},
                )
            ),
            *([Emit(first)] if end_mid_turn else []),
            *turn_steps,
            # (end_mid_turn: ScriptRunner's closing CompletedEvent lands in
            # the still-open turn, as any late event would.)
            *([] if end_mid_turn else [Return(answer="FIRST")]),
        ],
        engine="claude",
        resume_value=_TOKEN.value,
    )
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=presenter or MarkdownPresenter(),
        final_notify=True,
    )
    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=1, message_id=10, text="go"),
        resume_token=None,
    )
    return transport, transport.send_calls[0]["ref"]


def _turn_texts(
    transport: FakeTransport, run_progress: MessageRef, answer: str
) -> tuple[str, list[str]]:
    """(the turn's final text, every text its progress message showed before
    it). A pushed final is a new message; a silent one (Monitor tick) edits
    the progress message in place."""
    calls = [*transport.send_calls, *transport.edit_calls]
    finals = [c["message"].text for c in calls if answer in c["message"].text]
    assert len(finals) == 1
    progress_refs = {
        c["ref"]
        for c in transport.send_calls
        if c["ref"] != run_progress
        and answer not in c["message"].text
        and "FIRST" not in c["message"].text
    }
    assert progress_refs, "the turn never showed a progress message"
    progress = [
        c["message"].text
        for c in calls
        if c["ref"] in progress_refs and answer not in c["message"].text
    ]
    return finals[0], progress


@pytest.mark.parametrize(
    "reason",
    ["followup", "task_finished", "scheduled_wakeup", "monitor_event", "unknown"],
)
async def test_turn_final_carries_turn_complete_marker(reason: str) -> None:
    """#798: every successful live turn final shows the #333 marker, whatever
    started the turn; the turn's in-flight progress never does (the run's
    marker is stripped from the turn tracker and the final adds its own to
    the snapshot only)."""
    transport, run_progress = await _run_with_turn(
        Emit(_turn("started", reason=reason)),
        Emit(_action()),
        Emit(_turn("completed", reason=reason, ok=True, answer="TURN-2-ANSWER")),
    )
    final, progress = _turn_texts(transport, run_progress, "TURN-2-ANSWER")
    assert final.count(TURN_COMPLETE_MARKER) == 1
    assert "opus" in final  # the run's meta is kept alongside the marker
    assert all(TURN_COMPLETE_MARKER not in t for t in progress)


async def test_243_hidden_info_line_covers_a_live_turn() -> None:
    """The turn's own marker must not bring the 🏷 line back."""
    with apply_run_options(EngineRunOptions(show_info_line=False)):
        transport, run_progress = await _run_with_turn(
            Emit(_turn("started", reason="followup")),
            Emit(_action()),
            Emit(
                _turn("completed", reason="followup", ok=True, answer="TURN-2-ANSWER")
            ),
        )
    final, progress = _turn_texts(transport, run_progress, "TURN-2-ANSWER")
    assert all("\N{LABEL}" not in t for t in (final, *progress))


async def test_1871_verbose_applies_from_the_next_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/verbose had no effect until the open live session closed."""
    from untether.runners.mock import Wait
    from untether.telegram.bridge import TelegramPresenter
    from untether.telegram.commands import verbose

    monkeypatch.setattr(verbose, "_VERBOSE_OVERRIDES", {})

    class Set:
        """A ``Wait`` step that sends /verbose."""

        def __init__(self, value: str) -> None:
            self.value = value

        async def wait(self) -> None:
            verbose._VERBOSE_OVERRIDES[1] = self.value

    def turn(n: int) -> list[Emit]:
        write = Action(
            id=f"w{n}",
            kind="tool",
            title="save it",
            detail={"name": "Write", "input": {"file_path": f"/srv/turn{n}.md"}},
        )
        # A lone read doesn't open the turn's card; the write does, and the
        # card starts with both.
        read = replace(write, id=f"r{n}", title="read it", detail={**write.detail})
        read.detail["name"] = "Read"
        return [
            Emit(_turn("started", turn=n, reason="followup")),
            Emit(ActionEvent(engine="claude", action=read, phase="started")),
            Emit(ActionEvent(engine="claude", action=write, phase="started")),
            Emit(_turn("completed", turn=n, reason="followup", ok=True, answer="A")),
        ]

    transport, _ = await _run_with_turn(
        *turn(2),
        Wait(Set("verbose")),  # type: ignore[arg-type]
        *turn(3),
        Wait(Set("compact")),  # type: ignore[arg-type]
        *turn(4),
        presenter=TelegramPresenter(),
    )
    texts = [c["message"].text for c in (*transport.send_calls, *transport.edit_calls)]
    cards = [c["message"].text for c in transport.send_calls]
    cards = [text for text in cards if "read it" in text]
    assert len(cards) == 3  # every turn had one, and it's right from the start
    assert ["/srv/turn" in text for text in cards] == [False, True, False]
    assert [any(f"/srv/turn{n}.md" in t for t in texts) for n in (2, 3, 4)] == [
        False,
        True,
        False,
    ]


async def test_failed_turn_final_has_no_turn_complete_marker() -> None:
    transport, run_progress = await _run_with_turn(
        Emit(_turn("started", reason="followup")),
        Emit(_action()),
        Emit(
            _turn(
                "completed",
                reason="followup",
                ok=False,
                answer="TURN-2-ANSWER",
                error="API Error: overloaded",
            )
        ),
    )
    final, progress = _turn_texts(transport, run_progress, "TURN-2-ANSWER")
    assert TURN_COMPLETE_MARKER not in final
    assert all(TURN_COMPLETE_MARKER not in t for t in progress)


async def test_interrupted_turn_final_has_no_turn_complete_marker() -> None:
    """A turn the session ended under (router.aclose) is not "complete"."""
    transport, run_progress = await _run_with_turn(
        Emit(_turn("started", reason="task_finished", detail={"tasks": ["b1"]})),
        Emit(_action()),
        end_mid_turn=True,
    )
    final, progress = _turn_texts(
        transport, run_progress, "the session ended before this turn finished"
    )
    assert TURN_COMPLETE_MARKER not in final
    assert all(TURN_COMPLETE_MARKER not in t for t in progress)


@pytest.mark.parametrize(
    ("stop_reason", "ending"),
    [(None, "Cancelled"), ("max_elapsed", "Stopped: time limit")],
)
async def test_1815_cancelled_live_turn_is_in_the_export(
    stop_reason: str | None, ending: str
) -> None:
    """#1815: a follow-up or wake turn stopped mid-flight ends in /export too."""
    from untether.runners.mock import Wait
    from untether.telegram.commands.export import (
        _format_export_markdown,
        latest_session_for_chat,
    )

    chat_id = 18150
    token = ResumeToken(engine="claude", value=f"live-1815-{stop_reason}")
    transport = FakeTransport()
    runner = ScriptRunner(
        [
            Emit(StartedEvent(engine="claude", resume=token)),
            Emit(CompletedEvent(engine="claude", resume=token, ok=True, answer="ONE")),
            Emit(_turn("started", reason="followup")),
            Wait(anyio.Event()),
        ],
        engine="claude",
        resume_value=token.value,
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    running: dict[MessageRef, rb.RunningTask] = {}

    async def cancel_when_turn_open() -> None:
        while not any("ONE" in c["message"].text for c in transport.send_calls):
            await anyio.sleep(0.01)
        await anyio.sleep(0.05)
        (_, task), *_ = rb.unique_running_tasks(running)
        task.stop_reason = stop_reason
        task.cancel_requested.set()

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(cancel_when_turn_open)
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(channel_id=chat_id, message_id=10, text="go"),
                resume_token=None,
                running_tasks=running,
            )

    session = latest_session_for_chat(chat_id)
    assert session is not None
    export = _format_export_markdown(session.session_id, session.events, None)
    assert export.endswith(f"\n## Turn 2 (follow-up)\n\n## ✗ {ending}")


async def test_806_cancelled_turn_without_progress_replies_cancelled() -> None:
    """#806: /cancel of a follow-up turn that never grew a progress message
    (no tool yet, under the lazy-progress delay) replies ``cancelled`` to the
    turn's message — not the error final."""
    from untether.runners.mock import Wait

    first = CompletedEvent(engine="claude", resume=_TOKEN, ok=True, answer="FIRST")
    never = anyio.Event()
    transport = FakeTransport()
    runner = ScriptRunner(
        [
            Emit(StartedEvent(engine="claude", resume=_TOKEN)),
            Emit(first),
            Emit(_turn("started", reason="followup")),
            Wait(never),  # the turn is still running when /cancel lands
        ],
        engine="claude",
        resume_value=_TOKEN.value,
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    running: dict[MessageRef, rb.RunningTask] = {}

    async def cancel_when_turn_open() -> None:
        with anyio.fail_after(5):
            while not any("FIRST" in c["message"].text for c in transport.send_calls):
                await anyio.sleep(0.01)
            await anyio.sleep(0.05)
        (_, task), *_ = rb.unique_running_tasks(running)
        task.cancel_requested.set()

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(cancel_when_turn_open)
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(channel_id=1, message_id=10, text="go"),
                resume_token=None,
                running_tasks=running,
            )

    texts = [c["message"].text for c in (*transport.send_calls, *transport.edit_calls)]
    assert not any("session ended before this turn finished" in t for t in texts)
    cancelled = [c for c in transport.send_calls if "cancelled" in c["message"].text]
    assert len(cancelled) == 1
    assert cancelled[0]["options"].reply_to.message_id == 10
    # The run's own (already delivered) final is left alone.
    assert any("FIRST" in t for t in texts)


async def test_806_aborted_terminal_reason_turn_renders_cancelled() -> None:
    """#806: a turn the CLI reports as interrupted (``terminal_reason``
    ``aborted_*`` → ``usage["terminal_reason"]``) renders as cancelled, not
    as its partial answer."""
    transport, _run_progress = await _run_with_turn(
        Emit(_turn("started", reason="followup")),
        Emit(_action()),
        Emit(
            _turn(
                "completed",
                reason="followup",
                ok=True,
                answer="PARTIAL-ANSWER",
                usage={"terminal_reason": "aborted_tools"},
            )
        ),
    )
    texts = [c["message"].text for c in (*transport.send_calls, *transport.edit_calls)]
    assert not any("PARTIAL-ANSWER" in t for t in texts)
    assert any("cancelled" in t for t in texts)
    assert not any(TURN_COMPLETE_MARKER in t and "cancelled" in t for t in texts)


async def _run_errored_turn(
    monkeypatch: pytest.MonkeyPatch, *, cancel: bool
) -> list[str]:
    """#1443: a live follow-up turn whose engine ends it as an error
    (``ok=False``, no Claude ``terminal_reason``) — Codex's interrupted
    ``turn/completed``. With ``cancel`` the user's /cancel lands first and the
    engine's native interrupt lets that error reach the bridge."""
    from untether.runners.mock import Wait

    release = anyio.Event()

    class _Live:
        supports_steer = False
        log_ns = "codex"

        def add_listener(self, sid: str, cb) -> bool:
            return False

        async def close_steer_window(self, *a) -> bool:
            return False

        def followup_unstarted(self, sid: str) -> bool:
            return False

        async def interrupt_pending_turn(self, sid: str, **kw) -> bool:
            release.set()
            return True

        async def close(self, *a, **kw) -> bool:
            return False

    monkeypatch.setattr(rb, "live_backend", lambda engine: _Live())
    first = CompletedEvent(engine="claude", resume=_TOKEN, ok=True, answer="FIRST")
    transport = FakeTransport()
    runner = ScriptRunner(
        [
            Emit(StartedEvent(engine="claude", resume=_TOKEN)),
            Emit(first),
            Emit(_turn("started", reason="followup")),
            Emit(_action()),
            *([Wait(release)] if cancel else []),
            Emit(
                _turn(
                    "completed",
                    reason="followup",
                    ok=False,
                    answer="",
                    error="Codex turn interrupted",
                )
            ),
            Return(answer="FIRST"),
        ],
        engine="claude",
        resume_value=_TOKEN.value,
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    running: dict[MessageRef, rb.RunningTask] = {}

    async def cancel_when_turn_open() -> None:
        with anyio.fail_after(5):
            while not any("FIRST" in c["message"].text for c in transport.send_calls):
                await anyio.sleep(0.01)
            await anyio.sleep(0.05)
        (_, task), *_ = rb.unique_running_tasks(running)
        task.cancel_requested.set()

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            if cancel:
                tg.start_soon(cancel_when_turn_open)
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(channel_id=1, message_id=10, text="go"),
                resume_token=None,
                running_tasks=running,
            )
    return [c["message"].text for c in (*transport.send_calls, *transport.edit_calls)]


async def test_1443_cancelled_errored_turn_renders_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1443: /cancel during a later Codex turn renders ``cancelled``, not
    ``error · codex`` with the "send again" line."""
    from untether.error_hints import FALLBACK_HINT
    from untether.telegram.commands import export

    export._SESSION_HISTORY.clear()
    texts = await _run_errored_turn(monkeypatch, cancel=True)
    session = export.latest_session_for_chat(1)
    assert session is not None
    # #1815: the engine's own ending is in /export; no second one is added.
    endings = [e for e in session.events if e["type"] in ("completed", "cancelled")]
    assert [e.get("error") for e in endings] == [None, "Codex turn interrupted", None]
    assert all(e["type"] == "completed" for e in endings)
    assert any("cancelled" in t for t in texts)
    assert not any("Codex turn interrupted" in t for t in texts)
    assert not any(FALLBACK_HINT in t for t in texts)


async def test_1443_errored_turn_without_cancel_still_renders_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1443: the cancelled branch needs a /cancel — an engine error alone
    keeps its error final."""
    texts = await _run_errored_turn(monkeypatch, cancel=False)
    assert any("Codex turn interrupted" in t for t in texts)
    assert not any("`cancelled`" in t for t in texts)


async def test_806_aborted_turn_still_accounts_its_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#806 review: an aborted turn skips ``_deliver_final`` for its render,
    but its spend must still reach the #778 ledger, the daily total and the
    ``runner.completed`` log — otherwise it is lost if the session closes."""
    from structlog.testing import capture_logs

    from untether import cost_tracker
    from untether.session_costs import get_session_cost_ledger

    monkeypatch.setattr(cost_tracker, "_daily_cost", ("", 0.0))
    first = CompletedEvent(
        engine="claude",
        resume=_TOKEN,
        ok=True,
        answer="FIRST",
        usage={"total_cost_usd": 1.0, "num_turns": 1},
    )
    transport = FakeTransport()
    runner = ScriptRunner(
        [
            Emit(StartedEvent(engine="claude", resume=_TOKEN)),
            Emit(first),
            Emit(_turn("started", reason="followup")),
            Emit(_action()),
            Emit(
                _turn(
                    "completed",
                    reason="followup",
                    ok=True,
                    answer="PARTIAL-ANSWER",
                    resume=_TOKEN,
                    usage={
                        "terminal_reason": "aborted_tools",
                        "total_cost_usd": 1.5,
                        "num_turns": 2,
                    },
                )
            ),
        ],
        engine="claude",
        resume_value=_TOKEN.value,
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=1, message_id=10, text="go"),
            resume_token=None,
        )

    # Rendering is unchanged: cancelled, never the partial answer.
    texts = [c["message"].text for c in (*transport.send_calls, *transport.edit_calls)]
    assert not any("PARTIAL-ANSWER" in t for t in texts)
    assert any("cancelled" in t for t in texts)
    # Accounting: first result $1.00 + the aborted turn's $0.50 delta.
    assert get_session_cost_ledger().last("claude", _TOKEN.value) == pytest.approx(1.5)
    assert cost_tracker.get_daily_cost() == pytest.approx(1.5)
    completed_logs = [e for e in logs if e["event"] == "runner.completed"]
    assert [e.get("turn_cost_usd") for e in completed_logs] == [
        pytest.approx(1.0),
        pytest.approx(0.5),
    ]


async def test_806_aborted_turn_is_accounted_once_when_its_render_is_interrupted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#806 review: an aborted turn is accounted before its ``cancelled``
    render. When /cancel interrupts that render, ``aclose`` retries it and —
    if the retry fails too — delivers a synthetic final through
    ``_deliver_final``, which used to account the turn a second time
    (``runner.completed`` and /stats double-recorded)."""
    from structlog.testing import capture_logs

    from untether import cost_tracker, session_stats

    monkeypatch.setattr(cost_tracker, "_daily_cost", ("", 0.0))
    # #1732: a /cancel lets the render finish; it is cut off at this limit.
    monkeypatch.setattr(rb, "_EARLY_DELIVERY_TIMEOUT_S", 0.2)
    stats_runs: list[dict] = []
    monkeypatch.setattr(session_stats, "record_run", lambda **kw: stats_runs.append(kw))
    running: dict[MessageRef, rb.RunningTask] = {}
    cancelled_renders = {"n": 0}

    class _Transport(FakeTransport):
        async def _maybe_fail(self, message) -> None:
            if "cancelled" not in message.text:
                return
            cancelled_renders["n"] += 1
            if cancelled_renders["n"] == 1:
                # /cancel lands while the cancelled render is in flight.
                (_, task), *_ = rb.unique_running_tasks(running)
                task.cancel_requested.set()
                await anyio.sleep(5)
            raise RuntimeError("telegram down")

        async def send(self, *, channel_id, message, options=None):
            await self._maybe_fail(message)
            return await super().send(
                channel_id=channel_id, message=message, options=options
            )

        async def edit(self, *, ref, message, wait=True):
            await self._maybe_fail(message)
            return await super().edit(ref=ref, message=message, wait=wait)

    first = CompletedEvent(
        engine="claude",
        resume=_TOKEN,
        ok=True,
        answer="FIRST",
        usage={"total_cost_usd": 1.0, "num_turns": 1},
    )
    transport = _Transport()
    runner = ScriptRunner(
        [
            Emit(StartedEvent(engine="claude", resume=_TOKEN)),
            Emit(first),
            Emit(_turn("started", reason="followup")),
            Emit(_action()),
            Emit(
                _turn(
                    "completed",
                    reason="followup",
                    ok=True,
                    answer="PARTIAL-ANSWER",
                    resume=_TOKEN,
                    usage={
                        "terminal_reason": "aborted_tools",
                        "total_cost_usd": 1.5,
                        "num_turns": 2,
                    },
                )
            ),
        ],
        engine="claude",
        resume_value=_TOKEN.value,
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    with capture_logs() as logs, anyio.fail_after(20):
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=1, message_id=10, text="go"),
            resume_token=None,
            running_tasks=running,
        )

    assert cancelled_renders["n"] == 2  # interrupted, then retried by aclose
    completed_logs = [e for e in logs if e["event"] == "runner.completed"]
    assert len(completed_logs) == 2  # the run's result + the aborted turn
    assert len(stats_runs) == 2
    assert cost_tracker.get_daily_cost() == pytest.approx(1.5)


# ── #795 wake-turn reply anchor ──────────────────────────────────────────────

FOLLOWUP_REF = MessageRef(channel_id=1, message_id=20)


async def _followup_turn(router, turn: int = 2) -> None:
    await router.on_turn(
        _turn("started", turn=turn, reason="followup", command_uuid="u1")
    )
    await router.on_turn(
        _turn(
            "completed",
            turn=turn,
            reason="followup",
            ok=True,
            answer="ok",
            command_uuid="u1",
        )
    )


async def test_795_wake_turn_replies_to_the_turn_that_launched_its_task() -> None:
    rec = _Recorder()
    router = _router(rec, anchors={"u1": (FOLLOWUP_REF, None)})
    await _followup_turn(router)
    detail = {"tasks": ["bg b2"], "task_ids": ["b2"], "origin_turn": 2}
    await router.on_turn(_turn("started", turn=3, detail=detail))
    await router.on_turn(
        _turn("completed", turn=3, ok=True, answer="done", detail=detail)
    )
    assert rec.delivered[-1][5] == 20
    assert router.anchor_for_turn(3) == FOLLOWUP_REF
    assert router.last_reply_to == FOLLOWUP_REF


async def test_795_task_from_the_run_itself_replies_to_the_run_prompt() -> None:
    rec = _Recorder()
    router = _router(rec, anchors={"u1": (FOLLOWUP_REF, None)})
    await _followup_turn(router)
    detail = {"tasks": ["bg b1"], "task_ids": ["b1"], "origin_turn": 1}
    await router.on_turn(_turn("started", turn=3, detail=detail))
    await router.on_turn(
        _turn("completed", turn=3, ok=True, answer="done", detail=detail)
    )
    assert rec.delivered[-1][5] == 10


async def test_795_retro_attributed_turn_moves_its_reply_to_the_origin() -> None:
    """An ``unknown`` wake turn only learns its task at completion; its final
    (not yet sent) then replies to the launching follow-up."""
    rec = _Recorder()
    router = _router(rec, anchors={"u1": (FOLLOWUP_REF, None)})
    await _followup_turn(router)
    await router.on_turn(_turn("started", turn=3, reason="unknown"))
    assert router.current is not None and router.current.reply_to == USER_REF
    await router.on_turn(
        _turn(
            "completed",
            turn=3,
            reason="task_finished",
            ok=True,
            answer="report",
            detail={
                "tasks": ["bg b2"],
                "task_ids": ["b2"],
                "origin_turn": 2,
                "retro_attributed": True,
            },
        )
    )
    assert rec.delivered[-1][5] == 20


@pytest.mark.parametrize("detail", [{}, {"origin_turn": 9}, {"origin_turn": True}])
async def test_795_unknown_origin_falls_back_to_the_default(detail: dict) -> None:
    rec = _Recorder()
    router = _router(rec)
    await router.on_turn(_turn("started", turn=2, detail=detail))
    await router.on_turn(_turn("completed", turn=2, ok=True, answer="x", detail=detail))
    assert rec.delivered[-1][5] == 10


async def test_785_thinking_note_alone_opens_no_progress_when_filtered() -> None:
    """#785 part 2: with consolidation on, a wake turn's thinking note must
    not open a progress message (it may fold into the status message); a
    tool call still does."""
    rec = _Recorder()
    router = rb.FollowupTurnRouter(
        new_tracker=lambda: ProgressTracker(engine="claude"),
        create_progress=rec.create,
        close_progress=rec.close,
        deliver=rec.deliver,
        default_reply_to=USER_REF,
        followup_notify=False,
        anchor_for=None,
        progress_for=lambda evt: evt.action.kind != "note",
    )
    await router.on_turn(_turn("started", detail={"tasks": ["build"]}))
    note = ActionEvent(
        engine="claude",
        action=Action(id="claude.thinking.1", kind="note", title="hmm"),
        phase="completed",
        ok=True,
    )
    await router.on_event(note)
    assert rec.created == []
    assert router.current is not None
    assert router.current.tracker.action_count == 1  # still tracked
    await router.on_event(_action())
    assert rec.created == [2]


# ── #812: hook feedback turns ──────────────────────────────────────────────


async def test_812_hook_rewake_header_pushes_never_folds() -> None:
    """An asyncRewake hook's findings (security reviews) are always their own
    pushed message with a 🪝 header — never folded into a panel line (D-4)."""
    from untether.background_status import FOLDABLE_REASONS, wake_fold_decision

    assert "hook_rewake" not in FOLDABLE_REASONS
    assert "hook_rewake" in rb._TURN_PUSH_REASONS
    # Even a short, tool-free, ok answer — the exact shape that folds for
    # task_finished — does not fold.
    decision = wake_fold_decision(
        reason="hook_rewake",
        ok=True,
        answer="ok",
        substantive_actions=0,
        already_announced=False,
        live_tasks_remaining=0,
        batch_announced=True,
    )
    assert decision != "fold"

    rec = _Recorder()
    router = _router(rec)
    detail = {"hook": "Stop", "hook_event": "Stop"}
    await router.on_turn(_turn("started", reason="hook_rewake", detail=detail))
    await router.on_turn(
        _turn(
            "completed", reason="hook_rewake", ok=True, answer="finding", detail=detail
        )
    )
    _turn_no, ok, answer, header, notify, _reply = rec.delivered[0]
    assert (ok, answer) == (True, "finding")
    assert header == "\N{HOOK} Hook feedback — Stop"
    assert notify is True


async def test_812_retro_attributed_hook_rewake_gets_its_header() -> None:
    rec = _Recorder()
    router = _router(rec)
    await router.on_turn(_turn("started", reason="unknown"))
    await router.on_turn(
        _turn(
            "completed",
            reason="hook_rewake",
            ok=True,
            answer="finding",
            detail={"hook": "Stop", "hook_event": "Stop", "retro_attributed": True},
        )
    )
    _turn_no, _ok, _answer, header, notify, _reply = rec.delivered[0]
    assert header == "\N{HOOK} Hook feedback — Stop"
    assert notify is True


def test_812_hook_rewake_header_without_event() -> None:
    assert rb._turn_header(_turn("started", reason="hook_rewake")) == (
        "\N{HOOK} Hook feedback"
    )


_NOT_REPLANNED = (
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} Not re-planned: the approved"
    " plan's background agents are still running. Plan mode resumes when they"
    " finish."
)


@pytest.mark.parametrize(
    ("reason", "detail", "expected"),
    [
        # A follow-up has no header of its own: the line is the header.
        ("followup", {"plan_deferred": {"agents": 1}}, _NOT_REPLANNED),
        (
            "task_finished",
            {"tasks": ["lint"], "plan_deferred": {"agents": 2}},
            "\N{BELL} Background task finished — lint\n" + _NOT_REPLANNED,
        ),
        (
            "monitor_event",
            {"plan_deferred": {"agents": 1}},
            "\N{SATELLITE ANTENNA} Monitor\n" + _NOT_REPLANNED,
        ),
        # Without the flag, headers are unchanged.
        ("followup", {}, None),
        (
            "task_finished",
            {"tasks": ["lint"]},
            "\N{BELL} Background task finished — lint",
        ),
    ],
)
def test_383_turn_header_shows_not_replanned_line(
    reason: str, detail: dict, expected: str | None
) -> None:
    """#383 C4: a turn that runs unplanned because the approved plan's
    agents are still working says so under its header."""
    assert rb._turn_header(_turn("started", reason=reason, detail=detail)) == expected


async def test_383_deferred_followup_final_carries_the_line() -> None:
    rec = _Recorder()
    anchor = MessageRef(channel_id=1, message_id=55)
    router = _router(rec, anchors={"cmd-1": (anchor, None)})
    detail = {"plan_deferred": {"agents": 1}}
    await router.on_turn(
        _turn("started", reason="followup", command_uuid="cmd-1", detail=detail)
    )
    await router.on_turn(
        _turn(
            "completed",
            reason="followup",
            command_uuid="cmd-1",
            ok=True,
            answer="12:04",
            detail=detail,
        )
    )
    _turn_no, _ok, _answer, header, _notify, reply = rec.delivered[0]
    assert header == _NOT_REPLANNED
    assert reply == 55


_HG = "\N{HOURGLASS WITH FLOWING SAND} Closing session — "


@pytest.mark.parametrize(
    ("hooks", "count", "expected"),
    [
        (
            ["Stop"],
            None,
            f"{_HG}a background hook (Stop) was still running; its feedback "
            "wasn't delivered.",
        ),
        (
            ["Stop", "PostToolUse"],
            None,
            f"{_HG}2 background hooks (Stop, PostToolUse) were still running; "
            "their feedback wasn't delivered.",
        ),
        # #812: one live hook process among candidates of two events — one
        # hook that could be either, never "2 hooks".
        (
            ["Stop", "UserPromptSubmit"],
            1,
            f"{_HG}a background hook (Stop or UserPromptSubmit) was still "
            "running; its feedback wasn't delivered.",
        ),
        (
            ["Stop"],
            1,
            f"{_HG}a background hook (Stop) was still running; its feedback "
            "wasn't delivered.",
        ),
        (
            ["PostToolUse", "Stop", "UserPromptSubmit"],
            1,
            f"{_HG}a background hook (PostToolUse, Stop or UserPromptSubmit) "
            "was still running; its feedback wasn't delivered.",
        ),
        (
            ["Stop"],
            2,
            f"{_HG}2 background hooks (Stop) were still running; their "
            "feedback wasn't delivered.",
        ),
    ],
)
def test_812_closing_notice_hooks_variant(
    hooks: list[str], count: int | None, expected: str
) -> None:
    assert rb._live_closing_notice("idle_no_tasks", [], hooks, count) == expected


def test_812_closing_notice_hooks_and_tasks_both_named() -> None:
    text = rb._live_closing_notice("max_hold", ["a"], ["Stop"])
    first, second = text.split("\n")
    assert "background hook (Stop)" in first
    assert second == rb._live_closing_notice("max_hold", ["a"])


# ── #815: a turn's final header times it from when the CLI started it ─────


async def _timed_turn_final(*turn_steps: Emit, answer: str) -> str:
    """Run a live session whose first result lands at t=100 on a fake clock,
    then ``turn_steps`` (which move the clock via ``Emit(at=…)``); return the
    turn's final text."""
    clock = _FakeClock(start=100.0)
    first = CompletedEvent(engine="claude", resume=_TOKEN, ok=True, answer="FIRST")
    transport = FakeTransport()
    runner = ScriptRunner(
        [
            Emit(StartedEvent(engine="claude", resume=_TOKEN), at=100.0),
            Emit(first, at=100.0),
            *turn_steps,
        ],
        engine="claude",
        resume_value=_TOKEN.value,
        advance=clock.set,
    )
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=1, message_id=10, text="go"),
        resume_token=None,
        clock=clock,
    )
    calls = [*transport.send_calls, *transport.edit_calls]
    finals = [c["message"].text for c in calls if answer in c["message"].text]
    assert len(finals) == 1
    return finals[0]


async def test_815_tool_free_followup_turn_header_shows_its_real_elapsed() -> None:
    """The CLI announced the follow-up 7 s before its first frame (the
    answer itself, for a tool-free turn): the header must say 7s, not 0s."""
    final = await _timed_turn_final(
        Emit(_turn("started", reason="followup", started_ago_s=7.0), at=200.0),
        Emit(
            _turn("completed", reason="followup", ok=True, answer="TOOL-FREE"),
            at=200.0,
        ),
        answer="TOOL-FREE",
    )
    assert "· 7s" in final
    assert "· 0s" not in final
    assert final.count(TURN_COMPLETE_MARKER) == 1


async def test_815_tool_using_turn_elapsed_unchanged() -> None:
    final = await _timed_turn_final(
        Emit(_turn("started", reason="followup"), at=200.0),
        Emit(_action(), at=201.0),
        Emit(
            _turn("completed", reason="followup", ok=True, answer="WITH-TOOL"),
            at=205.0,
        ),
        answer="WITH-TOOL",
    )
    assert "· 5s" in final
    assert final.count(TURN_COMPLETE_MARKER) == 1


# ── #819: context-window use in turn headers ───────────────────────────────


def _telemetry(pct: int | None) -> ActionEvent:
    return ActionEvent(
        engine="claude",
        action=Action(
            id="claude.context",
            kind="telemetry",
            title="context",
            detail={"context_pct": pct},
        ),
        phase="updated",
    )


async def test_819_telemetry_does_not_force_turn_progress() -> None:
    """A status-line value never opens a wake turn's progress message (the
    lazy progress and #785 folding stay intact) but is still noted."""
    from untether.background_status import count_substantive_actions

    rec = _Recorder()
    router = _router(rec)
    await router.on_turn(_turn("started", detail={"tasks": ["build"]}))
    await router.on_event(_telemetry(30))
    assert rec.created == []
    assert router.current is not None
    tracker = router.current.tracker
    assert tracker.context_pct == 30
    assert tracker.action_count == 0
    assert count_substantive_actions(a.action for a in tracker.snapshot().actions) == 0
    await router.on_event(_action())
    assert rec.created == [2]


async def test_819_turn_final_header_shows_context_pct() -> None:
    transport, run_progress = await _run_with_turn(
        Emit(_turn("started", reason="followup")),
        Emit(_telemetry(30)),
        Emit(_action()),
        Emit(_telemetry(34)),
        Emit(_turn("completed", reason="followup", ok=True, answer="TURN-2-ANSWER")),
    )
    final, progress = _turn_texts(transport, run_progress, "TURN-2-ANSWER")
    header = final.splitlines()[0]
    assert header.endswith("· 34% ctx")
    assert "ctx" not in final.split("\n", 1)[1].replace("TURN-2-ANSWER", "")
    assert any("% ctx" in t.splitlines()[0] for t in progress)


def test_819_export_skips_telemetry_keeps_other_actions(monkeypatch) -> None:
    recorded: list[dict] = []
    monkeypatch.setattr(
        "untether.telegram.commands.export.record_session_event",
        lambda session_id, event, channel_id=0: recorded.append(event),
    )
    rb._record_export_event(_telemetry(40), _TOKEN)
    assert recorded == []
    rb._record_export_event(_action(), _TOKEN)
    assert [e["action"]["kind"] for e in recorded] == ["command"]


async def test_router_refreshes_progress_settings_at_each_turn_start() -> None:
    """rc15 integration finding (R15-19f): a hot-reloaded ``[progress]``
    toggle reached only the next spawned run; follow-up turns of a live
    session kept the old value. The router now fires a hook per turn start."""
    rec = _CancelRecorder()
    starts: list[int] = []
    router = rb.FollowupTurnRouter(
        new_tracker=lambda: ProgressTracker(engine="claude"),
        create_progress=rec.create,
        close_progress=rec.close,
        deliver=rec.deliver,
        default_reply_to=USER_REF,
        followup_notify=False,
        anchor_for={}.get,
        on_turn_started=lambda: starts.append(1),
    )
    await router.on_turn(_turn("started", turn=2, reason="followup"))
    await router.on_turn(_turn("completed", turn=2, reason="followup"))
    await router.on_turn(_turn("started", turn=3, reason="followup"))
    assert len(starts) == 2


def test_refresh_progress_settings_reaches_a_verbose_override(monkeypatch) -> None:
    from types import SimpleNamespace

    from untether.markdown import MarkdownFormatter
    from untether.telegram.bridge import TelegramPresenter

    default = TelegramPresenter(formatter=MarkdownFormatter(show_context_usage=True))
    override = TelegramPresenter(
        formatter=MarkdownFormatter(verbosity="verbose", show_context_usage=True)
    )
    monkeypatch.setattr(
        rb,
        "_load_progress_settings",
        lambda: SimpleNamespace(
            max_actions=3, verbosity="compact", show_context_usage=False
        ),
    )
    rb._refresh_progress_settings(default, override)
    assert default._formatter.show_context_usage is False
    assert override._formatter.show_context_usage is False
    assert override._formatter.max_actions == 3
    assert override._formatter.verbosity == "verbose"  # the override's own


# ── #418: /export records every turn of a live session ──────────────────────


def _turn_action(turn: int) -> ActionEvent:
    return ActionEvent(
        engine="claude",
        action=Action(id=f"toolu_t{turn}", kind="command", title=f"echo turn{turn}"),
        phase="completed",
        ok=True,
    )


async def test_418_export_records_every_live_turn() -> None:
    """Live finding: after one run plus three injected follow-ups (four
    turns), /export held only the first run's events — the follow-up and
    wake turns' events went to the turn router before the export recorder."""
    from untether.telegram.commands import export as export_mod

    export_mod._SESSION_HISTORY.clear()
    usage = {"total_cost_usd": 0.42, "num_turns": 9}
    steps: list[Emit] = [Emit(_turn_action(1))]
    for turn, reason in ((2, "followup"), (3, "followup"), (4, "task_finished")):
        steps += [
            Emit(_turn("started", turn=turn, reason=reason)),
            Emit(_turn_action(turn)),
            Emit(
                _turn(
                    "completed",
                    turn=turn,
                    reason=reason,
                    ok=True,
                    answer=f"ANSWER-{turn}",
                    resume=_TOKEN,
                    **({"usage": usage} if turn == 4 else {}),
                )
            ),
        ]
    await _run_with_turn(*steps, end_mid_turn=True)

    _ts, events, recorded_usage = export_mod._SESSION_HISTORY[(1, _TOKEN.value)]
    action_ids = [e["action"]["id"] for e in events if e["type"] == "action"]
    # Every turn's action, each exactly once (no double recording).
    assert action_ids == ["toolu_t1", "toolu_t2", "toolu_t3", "toolu_t4"]
    answers = [e["answer"] for e in events if e["type"] == "completed"]
    assert answers[:1] == ["FIRST"]
    assert [a for a in answers if a.startswith("ANSWER-")] == [
        "ANSWER-2",
        "ANSWER-3",
        "ANSWER-4",
    ]
    turns = [(e["turn"], e["reason"]) for e in events if e["type"] == "turn"]
    assert turns == [(2, "followup"), (3, "followup"), (4, "task_finished")]
    # The latest result's usage (session-cumulative for the live process).
    assert recorded_usage == usage

    md = export_mod._format_export_markdown(_TOKEN.value, events, recorded_usage)
    for needle in (
        "FIRST",
        "ANSWER-2",
        "ANSWER-3",
        "ANSWER-4",
        "echo turn4",
        "## Turn 2 (follow-up)",
        "## Turn 4 (background task finished)",
    ):
        assert needle in md
    export_mod._SESSION_HISTORY.clear()


# ── #890: repeat usage-limit errors from wake turns coalesce ────────────────

_CAP = "You've hit your session limit · resets 5:30pm (Australia/Melbourne)"


def _capped_turn(
    turn: int,
    *,
    reason: str = "task_finished",
    head: str = _CAP,
    latched: bool = True,
) -> list[Emit]:
    usage: dict = {"num_turns": 1, "total_cost_usd": 45.25}
    if latched:
        usage["usage_limit_latched"] = True
    return [
        Emit(
            _turn("started", turn=turn, reason=reason, detail={"tasks": [f"t{turn}"]})
        ),
        Emit(
            _turn(
                "completed",
                turn=turn,
                reason=reason,
                ok=False,
                answer="",
                error=f"{head}\nsession: 681bd6d5 · live turn {turn} · turns: 1",
                resume=_TOKEN,
                usage=usage,
            )
        ),
    ]


def _cap_messages(transport: FakeTransport, needle: str = "hit your session limit"):
    return [c for c in transport.send_calls if needle in c["message"].text]


async def test_890_repeat_capped_wake_errors_fold_into_the_first() -> None:
    """#890: once the limit is latched, each later background wake fails at
    once with the same message — one error final, edited with a counter, not
    one push per wake."""
    transport, _ = await _run_with_turn(
        *_capped_turn(2), *_capped_turn(3), *_capped_turn(4), end_mid_turn=True
    )
    sent = _cap_messages(transport)
    assert len(sent) == 1
    ref = sent[0]["ref"]
    edits = [c["message"].text for c in transport.edit_calls if c["ref"] == ref]
    assert edits, "the first error final was never updated"
    assert "+1 more background wake-up hit the same limit" in edits[0]
    assert "+2 more background wake-ups hit the same limit" in edits[-1]
    # Emoji first, as every footer line, or a reply to it loses its project.
    (line,) = [ln for ln in edits[-1].splitlines() if "more background" in ln]
    assert starts_with_pictograph(line)
    # The first error's own text survives the edits.
    assert "hit your session limit" in edits[-1]
    assert "Background task finished" in edits[-1]


async def test_823_capped_repeat_counter_edit_names_final_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#823: the #890 counter edit rewrites an error *final*, so a failed
    edit (e.g. the user deleted that message) must log ``kind=final``, not
    ``kind=None``."""
    from tests import telegram_fakes
    from untether.transport import current_message_kind

    kinds: list[tuple[MessageRef, str | None]] = []
    base_edit = telegram_fakes.FakeTransport.edit

    async def edit(self, *, ref, message, wait=True):  # type: ignore[no-untyped-def]
        kinds.append((ref, current_message_kind()))
        return await base_edit(self, ref=ref, message=message, wait=wait)

    monkeypatch.setattr(telegram_fakes.FakeTransport, "edit", edit)
    transport, _ = await _run_with_turn(
        *_capped_turn(2), *_capped_turn(3), end_mid_turn=True
    )
    ref = _cap_messages(transport)[0]["ref"]
    counter_kinds = [kind for edited, kind in kinds if edited == ref]
    assert counter_kinds, "the first error final was never updated"
    assert set(counter_kinds) == {"final"}


async def test_890_consolidation_off_keeps_one_message_per_wake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``consolidate_wake_turns = false`` (the #785 kill switch) keeps the
    rc12 delivery: every capped wake error is its own message."""
    import untether.runner_bridge as bridge_mod
    from untether.settings import ProgressSettings

    settings = ProgressSettings(consolidate_wake_turns=False)
    monkeypatch.setattr(bridge_mod, "_load_progress_settings", lambda: settings)
    transport, _ = await _run_with_turn(
        *_capped_turn(2), *_capped_turn(3), end_mid_turn=True
    )
    assert len(_cap_messages(transport)) == 2


async def test_890_different_or_unlatched_errors_get_their_own_message() -> None:
    """Only the same latched limit message coalesces: another error, an
    unlatched error and a user's follow-up all keep their own final."""
    other = "You've hit your weekly limit · resets 9:00am (Australia/Melbourne)"
    transport, _ = await _run_with_turn(
        *_capped_turn(2),
        *_capped_turn(3, head=other),
        *_capped_turn(4, latched=False),
        *_capped_turn(5, reason="followup"),
        end_mid_turn=True,
    )
    assert len(_cap_messages(transport)) == 3
    assert len(_cap_messages(transport, "weekly limit")) == 1
    assert not any(
        "more background wake-up" in c["message"].text for c in transport.edit_calls
    )


def _ok_wake_turn(turn: int, *, reason: str = "monitor_event") -> list[Emit]:
    return [
        Emit(_turn("started", turn=turn, reason=reason)),
        Emit(
            _turn(
                "completed",
                turn=turn,
                reason=reason,
                ok=True,
                answer="Still waiting.",
                resume=_TOKEN,
                usage={"num_turns": 1},
            )
        ),
    ]


async def test_890_successful_wake_that_folds_starts_afresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wake turn that got through means the limit lifted, even when its
    short ack folds into the background panel: a later cap is a fresh
    (pushed) error, not a counter edited into the hours-old one."""
    from types import SimpleNamespace

    import untether.runner_bridge as bridge_mod

    target = SimpleNamespace(breakouts=0)
    folded: list[str] = []

    async def fake_fold(self, text: str, **_kw) -> bool:
        folded.append(text)
        return True

    monkeypatch.setattr(
        bridge_mod.BackgroundStatusManager,
        "fold_target",
        property(lambda self: target),
    )
    monkeypatch.setattr(bridge_mod.BackgroundStatusManager, "fold", fake_fold)
    transport, _ = await _run_with_turn(
        *_capped_turn(2), *_ok_wake_turn(3), *_capped_turn(4), end_mid_turn=True
    )
    assert folded == ["Still waiting."]
    assert len(_cap_messages(transport)) == 2
    assert not any(
        "more background wake-up" in c["message"].text for c in transport.edit_calls
    )


async def test_890_cancelled_wake_turn_starts_afresh() -> None:
    """A cancelled turn also ends the run of repeats: the next cap gets its
    own message."""
    transport, _ = await _run_with_turn(
        *_capped_turn(2),
        Emit(_turn("started", turn=3, reason="task_finished")),
        Emit(
            _turn(
                "completed",
                turn=3,
                reason="task_finished",
                ok=True,
                answer="PARTIAL",
                resume=_TOKEN,
                usage={"terminal_reason": "aborted_tools"},
            )
        ),
        *_capped_turn(4),
        end_mid_turn=True,
    )
    assert len(_cap_messages(transport)) == 2
    assert not any(
        "more background wake-up" in c["message"].text for c in transport.edit_calls
    )


# ── #928: the CLI's no-query results never reach Telegram ──────────────────

from structlog.testing import capture_logs  # noqa: E402

from untether.model import ResumeToken  # noqa: E402


async def test_928_router_drops_no_query_turn_silently() -> None:
    rec = _Recorder()
    router = _router(rec)
    await router.on_turn(_turn("started", 3, "unknown"))
    assert router.current is not None
    with capture_logs() as logs:
        await router.on_turn(_turn("completed", 3, "no_query", ok=True, answer=""))
    assert rec.delivered == []
    assert rec.created == []
    assert rec.closed == [3]
    assert router.current is None
    assert router.turns_delivered == 0
    (dropped,) = [e for e in logs if e["event"] == "live_turn.no_query_dropped"]
    assert dropped["log_level"] == "debug"
    assert dropped["matched"] is True and dropped["had_progress"] is False


async def test_928_router_no_query_without_open_turn_is_ignored() -> None:
    rec = _Recorder()
    router = _router(rec)
    await router.on_turn(_turn("completed", 4, "no_query", ok=True, answer=""))
    assert rec.delivered == []
    assert rec.closed == []
    assert router.current is None
    assert router.turns_delivered == 0


async def test_928_router_no_query_closes_created_progress() -> None:
    rec = _Recorder()
    router = _router(rec)
    await router.on_turn(_turn("started", 3, "unknown"))
    await router.on_event(_action())  # forces the progress message
    assert rec.created == [3]
    with capture_logs() as logs:
        await router.on_turn(_turn("completed", 3, "no_query", ok=True, answer=""))
    assert rec.closed == [3]
    assert rec.delivered == []
    # #1015: no final replaces it, so the progress message is discarded.
    assert rec.discarded == [3]
    (dropped,) = [e for e in logs if e["event"] == "live_turn.no_query_dropped"]
    assert dropped["had_progress"] is True


async def test_1015_no_query_discards_progress_before_close() -> None:
    """#1015: a wake turn that grew a progress message and then ended as
    ``no_query`` discards that message (no final will replace it), before
    the turn's close, and delivers nothing."""
    rec = _Recorder()
    order: list[str] = []
    real_discard, real_close = rec.discard, rec.close

    async def discard(ctx):
        order.append("discard")
        await real_discard(ctx)

    async def close(ctx):
        order.append("close")
        await real_close(ctx)

    router = rb.FollowupTurnRouter(
        new_tracker=lambda: ProgressTracker(engine="claude"),
        create_progress=rec.create,
        close_progress=close,
        deliver=rec.deliver,
        default_reply_to=USER_REF,
        followup_notify=False,
        discard_progress=discard,
    )
    await router.on_turn(_turn("started", 3, "unknown"))
    await router.on_event(_action())
    assert rec.created == [3]
    await router.on_turn(_turn("completed", 3, "no_query", ok=True, answer=""))
    assert rec.discarded == [3]
    assert rec.closed == [3]
    assert rec.delivered == []
    assert order == ["discard", "close"]
    assert router.current is None


async def test_1015_drop_without_discard_callback_still_closes() -> None:
    """The callback is optional: a router without one keeps the #928 drop."""
    rec = _Recorder()
    router = rb.FollowupTurnRouter(
        new_tracker=lambda: ProgressTracker(engine="claude"),
        create_progress=rec.create,
        close_progress=rec.close,
        deliver=rec.deliver,
        default_reply_to=USER_REF,
        followup_notify=False,
    )
    await router.on_turn(_turn("started", 3, "unknown"))
    await router.on_event(_action())
    await router.on_turn(_turn("completed", 3, "no_query", ok=True, answer=""))
    assert rec.closed == [3]
    assert rec.delivered == []


async def test_1015_progress_never_created_for_a_finished_turn() -> None:
    """#1015 latent race: a progress request that passed its "is this turn
    still current" check, then waited on the lock the ``no_query`` drop
    held, must not create a progress message for the finished turn."""
    rec = _Recorder()
    lock_held = anyio.Event()

    async def slow_close(ctx):
        rec.closed.append(ctx.turn)
        lock_held.set()
        await anyio.sleep(0.05)  # the drop still holds the lock

    router = rb.FollowupTurnRouter(
        new_tracker=lambda: ProgressTracker(engine="claude"),
        create_progress=rec.create,
        close_progress=slow_close,
        deliver=rec.deliver,
        default_reply_to=USER_REF,
        followup_notify=False,
        discard_progress=rec.discard,
    )
    await router.on_turn(_turn("started", 3, "unknown"))
    ctx = router.current
    assert ctx is not None

    async def late_request() -> None:
        # A caller that saw the turn current a moment ago.
        await lock_held.wait()
        await router._ensure_progress(ctx)

    async with anyio.create_task_group() as tg:
        tg.start_soon(late_request)
        await router.on_turn(_turn("completed", 3, "no_query", ok=True, answer=""))
    assert rec.created == []
    assert rec.delivered == []
    assert rec.closed == [3]


@pytest.mark.parametrize("opened_as", ["hook_rewake", "unknown"])
async def test_928_no_empty_hook_rewake_reaches_telegram(opened_as: str) -> None:
    """Review amendment 1: a no-query tail that ``init`` opened on a hook
    hint must never become an empty pushed ``🪝 Hook feedback``."""
    rec = _Recorder()
    router = _router(rec)
    await router.on_turn(
        _turn("started", 3, opened_as, detail={"hook_event": "PostToolUse"})
    )
    await router.on_turn(_turn("completed", 3, "no_query", ok=True, answer=""))
    assert rec.delivered == []
    # The real rewake turn that follows still pushes.
    await router.on_turn(
        _turn("started", 4, "hook_rewake", detail={"hook_event": "Stop"})
    )
    await router.on_turn(
        _turn("completed", 4, "hook_rewake", ok=True, answer="finding")
    )
    assert len(rec.delivered) == 1
    turn, ok, answer, header, notify, _ = rec.delivered[0]
    assert (turn, ok, answer, notify) == (4, True, "finding", True)
    assert header is not None and "Hook feedback" in header


def test_928_export_drops_the_no_query_turn() -> None:
    from untether.telegram.commands.export import _format_export_markdown

    events = [
        {"type": "started", "engine": "claude", "title": "m"},
        {"type": "completed", "ok": True, "answer": "first"},
        {"type": "turn", "phase": "started", "turn": 2, "reason": "unknown"},
        {"type": "turn_dropped", "turn": 2, "reason": "no_query"},
        {"type": "turn", "phase": "started", "turn": 3, "reason": "task_finished"},
        {"type": "completed", "ok": True, "answer": "a2 done", "turn": 3},
    ]
    text = _format_export_markdown("sid", events, None)
    assert "## Turn 2" not in text
    assert "## Turn 3 (background task finished)" in text
    assert text.count("✓ Completed") == 2


def test_928_record_export_event_marks_no_query_dropped(monkeypatch) -> None:
    recorded: list[dict] = []
    from untether.telegram.commands import export as export_mod

    monkeypatch.setattr(
        export_mod,
        "record_session_event",
        lambda sid, evt, **kw: recorded.append(evt),
    )
    resume = ResumeToken(engine="claude", value="sid")
    rb._record_export_event(
        _turn("completed", 3, "no_query", ok=True, answer=""), resume
    )
    assert recorded == [{"type": "turn_dropped", "turn": 3, "reason": "no_query"}]


class _OrderedTransport(FakeTransport):
    """Records sends, edits and deletes in one ordered log."""

    def __init__(self) -> None:
        super().__init__()
        self.ops: list[tuple[str, MessageRef]] = []

    async def send(self, **kw):
        ref = await super().send(**kw)
        self.ops.append(("send", ref))
        return ref

    async def edit(self, **kw):
        self.ops.append(("edit", kw["ref"]))
        return await super().edit(**kw)

    async def delete(self, *, ref):
        self.ops.append(("delete", ref))
        return await super().delete(ref=ref)


async def test_1015_no_query_turn_deletes_its_progress_message() -> None:
    """#1015 end to end: a wake turn that showed a progress message (an
    action forced it) and then closed as ``no_query`` deletes that message,
    rather than leaving an orphan ``working · 0s`` with a live cancel button,
    and sends no final for the turn."""
    transport = _OrderedTransport()
    _, run_progress = await _run_with_turn(
        Emit(_turn("started", 3, reason="unknown")),
        Emit(_action()),
        Emit(_turn("completed", 3, reason="no_query", ok=True, answer="")),
        transport=transport,
    )
    turn_progress = [
        c["ref"]
        for c in transport.send_calls
        if c["ref"] != run_progress and "working" in c["message"].text
    ]
    assert len(turn_progress) == 1, transport.send_calls
    (ref,) = turn_progress
    assert ref in transport.delete_calls
    # Deleted last: no repaint (with its cancel keyboard) lands after it.
    touches = [op for op, r in transport.ops if r == ref]
    assert touches[-1] == "delete", touches
    # The turn sent nothing but its progress message (the run's own FIRST
    # final is the only other send).
    others = [
        c
        for c in transport.send_calls
        if c["ref"] not in (run_progress, ref) and "FIRST" not in c["message"].text
    ]
    assert others == [], others


async def test_1017_silent_followup_turn_progress_header_ticks(monkeypatch) -> None:
    """#1017 end to end (handle_message → FollowupTurnRouter →
    ``_create_turn_progress``): a follow-up turn that thinks for a minute with
    no tool call has its own progress message repainted by the heartbeat —
    it used to read ``working · claude · 0s`` until the answer arrived."""
    from untether import runner_bridge as rb
    from untether.settings import ProgressSettings

    monkeypatch.setattr(rb, "_TURN_LAZY_PROGRESS_S", 0.01)
    monkeypatch.setattr(
        rb,
        "_load_progress_settings",
        lambda: ProgressSettings().model_copy(
            update={"heartbeat_interval": 0.02, "min_render_interval": 0.0}
        ),
    )
    clock = _FakeClock(start=0.0)
    transport = FakeTransport()
    runner = ScriptRunner(
        [
            Emit(StartedEvent(engine="claude", resume=_TOKEN, meta={"model": "opus"})),
            Emit(_turn("started", 2, reason="followup")),
            Sleep(0.1),  # the turn's lazy progress message goes up
            Advance(65.0),  # a minute of silent thinking
            Sleep(0.2),
            Emit(_turn("completed", 2, reason="followup", ok=True, answer="SECOND")),
            Return(answer="FIRST"),
        ],
        engine="claude",
        resume_value=_TOKEN.value,
        advance=clock.set,
    )
    await handle_message(
        ExecBridgeConfig(
            transport=transport, presenter=MarkdownPresenter(), final_notify=True
        ),
        runner=runner,
        incoming=IncomingMessage(channel_id=1, message_id=10, text="go"),
        resume_token=None,
        clock=clock,
    )
    run_progress = transport.send_calls[0]["ref"]
    _, progress = _turn_texts(transport, run_progress, "SECOND")
    assert "0s" in progress[0], progress
    assert any("1m" in text for text in progress[1:]), progress


async def test_1072_abs_cap_closing_notice_follows_the_turns_final(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1072: the session reached its time limit and closes right after a
    turn's result (between turns, with a background task to name). The
    lifecycle's ``closing`` notice can fire while that turn's final is still
    being rendered; it must reach the chat after the final, not before."""
    from untether import runner_bridge as rb
    from untether.markdown import MarkdownPresenter
    from untether.runners.mock import Return, ScriptRunner, Wait
    from untether.transport import MessageRef, RenderedMessage, SendOptions

    texts: list[str] = []

    class _Transport:
        def __init__(self) -> None:
            self._next = 1

        async def send(
            self,
            *,
            channel_id: int | str,
            message: RenderedMessage,
            options: SendOptions | None = None,
        ) -> MessageRef:
            texts.append(message.text)
            self._next += 1
            return MessageRef(channel_id=channel_id, message_id=self._next)

        async def edit(
            self, *, ref: MessageRef, message: RenderedMessage, wait: bool = True
        ) -> MessageRef:
            texts.append(message.text)
            return ref

        async def delete(self, *, ref: MessageRef) -> bool:
            return True

        async def close(self) -> None:
            return None

    listeners: list = []
    subscribed = anyio.Event()

    class _Live:
        def add_listener(self, sid: str, cb) -> bool:
            listeners.append(cb)
            subscribed.set()
            return True

    monkeypatch.setattr(rb, "live_backend", lambda engine: _Live())
    finish = anyio.Event()
    runner = ScriptRunner(
        [Wait(finish), Return(answer="THE FINAL ANSWER")], engine="codex"
    )
    cfg = rb.ExecBridgeConfig(
        transport=_Transport(), presenter=MarkdownPresenter(), final_notify=True
    )
    payload = {"reason": "abs_cap", "tasks": ["bg job"], "mid_turn": False}

    async def _run() -> None:
        await rb.handle_message(
            cfg,
            runner=runner,
            incoming=rb.IncomingMessage(channel_id=123, message_id=10, text="do it"),
            resume_token=None,
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(_run)
        with anyio.fail_after(5):
            await subscribed.wait()
        # The lifecycle closes while the final hasn't been handed over yet.
        tg.start_soon(listeners[0], "closing", payload)
        await anyio.sleep(0.2)
        finish.set()

    final_at = next(i for i, t in enumerate(texts) if "THE FINAL ANSWER" in t)
    notice_at = next(i for i, t in enumerate(texts) if "Closing session" in t)
    assert final_at < notice_at


async def test_1072_mid_turn_cap_notice_is_not_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A turn cut short at the cap has no final yet: its notice is sent at
    once (the wait is only for a close between turns)."""
    from untether import runner_bridge as rb
    from untether.markdown import MarkdownPresenter
    from untether.runners.mock import Return, ScriptRunner, Wait

    listeners: list = []
    subscribed = anyio.Event()

    class _Live:
        def add_listener(self, sid: str, cb) -> bool:
            listeners.append(cb)
            subscribed.set()
            return True

    monkeypatch.setattr(rb, "live_backend", lambda engine: _Live())
    finish = anyio.Event()
    transport = FakeTransport()
    runner = ScriptRunner([Wait(finish), Return(answer="LATE")], engine="codex")
    cfg = rb.ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )

    async def _run() -> None:
        await rb.handle_message(
            cfg,
            runner=runner,
            incoming=rb.IncomingMessage(channel_id=123, message_id=10, text="do it"),
            resume_token=None,
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(_run)
        with anyio.fail_after(5):
            await subscribed.wait()
        with anyio.fail_after(1):
            await listeners[0](
                "closing",
                {"reason": "abs_cap", "tasks": [], "mid_turn": True, "max_s": 600.0},
            )
        await anyio.wait_all_tasks_blocked()
        sent = [c["message"].text for c in transport.send_calls]
        assert any("Closing session" in t for t in sent)
        finish.set()


@pytest.mark.parametrize("quarantined", [False, True])
async def test_1877_a_slow_stopping_notice_does_not_cost_the_next_one(
    monkeypatch: pytest.MonkeyPatch, quarantined: bool
) -> None:
    """Claude was gone at once, but "Stopping" took more than the 5 s its
    teardown waits: how the stop ended was never said."""
    from untether.markdown import MarkdownPresenter
    from untether.runners.mock import Return, ScriptRunner, Wait

    listeners: list = []

    class _Live:
        def add_listener(self, sid: str, cb) -> bool:
            listeners.append(cb)
            return True

    class _Slow(FakeTransport):
        async def send(self, *, channel_id, message, options=None):
            if "Stopping" in message.text:
                stopping.set()
                await release.wait()
            return await super().send(
                channel_id=channel_id, message=message, options=options
            )

    monkeypatch.setattr(rb, "live_backend", lambda engine: _Live())
    stopping, release, finish = anyio.Event(), anyio.Event(), anyio.Event()
    transport = _Slow()
    cfg = rb.ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )

    async def close() -> None:
        while not listeners:
            await anyio.sleep(0.01)
        await listeners[0]("closing", {"reason": "abs_cap", "mid_turn": True})

    # The time limit's notices need no answer first (#887).
    monkeypatch.setattr(rb, "_live_closing_notice", lambda *_a, **_k: "Stopping 1 task")

    async def teardown() -> None:
        await stopping.wait()
        with anyio.move_on_after(0.2):  # the 5 s of the real one
            await listeners[0](
                "closed", {"reason": "abs_cap", "quarantined": quarantined}
            )
        release.set()
        finish.set()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            tg.start_soon(close)
            tg.start_soon(teardown)
            await rb.handle_message(
                cfg,
                runner=ScriptRunner(
                    [Wait(finish), Return(answer="OK")], engine="codex"
                ),
                incoming=rb.IncomingMessage(channel_id=1, message_id=10, text="go"),
                resume_token=None,
            )
    sent = [c["message"].text for c in transport.send_calls]
    said = [t for t in sent if "Stopping" in t or "session" in t]
    assert said == ["Stopping 1 task", rb._live_closed_notice(quarantined, "abs_cap")]


_CODEX_LINE = (
    "Codex plugin jobs stop when the session closes, and their results can't "
    "be fetched afterwards."
)


def test_1186_closing_notice_names_codex_job() -> None:
    """#1186 step 3: a Codex plugin job a close stops is named beside the
    native tasks (same count and wording), plus one line saying its result
    is gone; without jobs the text is exactly today's."""
    job = "Codex Task task-mi3k2x-a8f9q1"
    assert rb._live_closing_notice("cancel", [], codex_jobs=[job]) == (
        f"\N{BLACK SQUARE FOR STOP} Stopping 1 background task: {job}.\n{_CODEX_LINE}"
    )
    # The abs_cap close that ends a hold: no native task, one job.
    assert rb._live_closing_notice("abs_cap", [], codex_jobs=[job]) == (
        "\N{HOURGLASS WITH FLOWING SAND} Closing session — 1 background task "
        f"still running at the session time limit: {job}. Stopping it.\n{_CODEX_LINE}"
    )
    assert rb._live_closing_notice("drain", ["bg a"], codex_jobs=[job]) == (
        "\N{HOURGLASS WITH FLOWING SAND} Untether is restarting — stopping "
        f"2 background tasks: bg a, {job}.\n{_CODEX_LINE}"
    )
    for reason in ("cancel", "drain", "max_hold", "abs_cap"):
        assert rb._live_closing_notice(
            reason, ["a"], codex_jobs=[]
        ) == rb._live_closing_notice(reason, ["a"])


async def test_1186_closing_listener_announces_codex_job_only_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1186 step 3: a close whose only casualty is a Codex plugin job (no
    native task, no hook) — the time-limit close that ends a hold — still
    reaches the chat (it used to return early with nothing to name)."""
    from untether.markdown import MarkdownPresenter
    from untether.runners.mock import Return, ScriptRunner

    listeners: list = []

    class _Live:
        def add_listener(self, sid: str, cb) -> bool:
            listeners.append(cb)
            return True

    monkeypatch.setattr(rb, "live_backend", lambda engine: _Live())
    transport = FakeTransport()
    await rb.handle_message(
        rb.ExecBridgeConfig(
            transport=transport, presenter=MarkdownPresenter(), final_notify=True
        ),
        runner=ScriptRunner([Return(answer="DONE")], engine="codex"),
        incoming=rb.IncomingMessage(channel_id=123, message_id=10, text="go"),
        resume_token=None,
    )
    before = len(transport.send_calls)
    with anyio.fail_after(2):
        await listeners[0](
            "closing",
            {
                "reason": "abs_cap",
                "tasks": [],
                "mid_turn": False,
                "codex_jobs": ["Codex Task task-x"],
            },
        )
    sent = [c["message"].text for c in transport.send_calls[before:]]
    assert len(sent) == 1
    assert "Codex Task task-x" in sent[0]
    assert sent[0].endswith(_CODEX_LINE)


# ── #1468: a turn's ephemeral cleanup never holds the event pull ─────────────


async def test_1468_turn_ephemeral_cleanup_does_not_hold_the_reader() -> None:
    """#1468: closing a live turn deletes its ephemeral messages (the
    "❌ Denied" feedback a Deny tap leaves). Those deletes wait out group-chat
    pacing (3 s each, lowest priority), so awaiting them inside the run's
    event pull held Codex's reader ~12 s after a Deny, and a queued
    follow-up waited. The runner must be resumed while they are pending,
    and they still land before the run ends."""
    turn_done = _turn("completed", reason="followup", ok=True, answer="TURN-2")
    resumed = anyio.Event()
    seen_resumed_in_delete: list[bool] = []
    feedback_ids: set[int] = set()

    class _Transport(FakeTransport):
        async def send(self, *, channel_id, message, options=None):
            ref = await super().send(
                channel_id=channel_id, message=message, options=options
            )
            # Every message anchors a feedback message, as a Deny tap's does.
            feedback = MessageRef(
                channel_id=channel_id, message_id=1000 + ref.message_id
            )
            feedback_ids.add(feedback.message_id)
            rb.register_ephemeral_message(channel_id, ref.message_id, feedback)
            return ref

        async def delete(self, *, ref: MessageRef) -> bool:
            if ref.message_id in feedback_ids:
                # Pre-fix this ran inside the pull, so the runner never
                # resumed while it waited.
                with anyio.move_on_after(1.0):
                    await resumed.wait()
                seen_resumed_in_delete.append(resumed.is_set())
            return await super().delete(ref=ref)

    class _Runner(ScriptRunner):
        async def run(self, prompt, resume):
            async for evt in super().run(prompt, resume):
                yield evt
                if evt is turn_done:
                    resumed.set()  # the bridge pulled the next event

    transport = _Transport()
    runner = _Runner(
        [
            Emit(_turn("started", reason="followup")),
            Emit(_action()),
            Emit(turn_done),
            Return(answer="FIRST"),
        ],
        engine="claude",
        resume_value=_TOKEN.value,
    )
    with anyio.fail_after(10):
        await handle_message(
            ExecBridgeConfig(
                transport=transport, presenter=MarkdownPresenter(), final_notify=True
            ),
            runner=runner,
            incoming=IncomingMessage(channel_id=1, message_id=10, text="go"),
            resume_token=None,
        )
    assert seen_resumed_in_delete, "the turn's feedback message was never deleted"
    assert all(seen_resumed_in_delete)


# --- the cancel button on a follow-up's card, from the turn's start ----------

_CARD = MessageRef(channel_id=123, message_id=900)


class _PacedTransport(FakeTransport):
    """The follow-up's card can't be edited until ``paced`` is set (Telegram's
    pacing in a busy chat); ``lost``: the edit then fails."""

    def __init__(self, *, lost: bool = False) -> None:
        super().__init__()
        self.editing, self.paced = anyio.Event(), anyio.Event()
        self.lost = lost

    async def edit(self, *, ref, message, wait=True):
        if ref == _CARD:
            self.editing.set()
            await self.paced.wait()
            if self.lost:
                return None
        return await super().edit(ref=ref, message=message, wait=wait)


class _FollowupRunner:
    """Answers, then runs one follow-up turn, then stays open for ``close``."""

    def __init__(self, engine: str, *, action: bool = True) -> None:
        self.engine = engine
        self.action = action
        self.opened, self.finish = anyio.Event(), anyio.Event()
        self.turn_done, self.close = anyio.Event(), anyio.Event()

    def format_resume(self, token: ResumeToken) -> str:
        return f"`{self.engine} resume {token.value}`"

    def is_resume_line(self, line: str) -> bool:
        return False

    async def run(self, prompt: str, resume: ResumeToken | None):
        from untether.events import EventFactory

        factory = EventFactory(self.engine)
        token = ResumeToken(engine=self.engine, value="sid-card")
        yield factory.started(token, title=self.engine)
        yield factory.completed_ok(answer="FIRST", resume=token)
        turn = {"turn": 2, "reason": "followup", "command_uuid": "uuid-card"}
        yield factory.turn_started(**turn)
        self.opened.set()
        if self.action:
            yield factory.action_started(action_id="a", kind="command", title="sleep")
        await self.finish.wait()
        yield factory.turn_completed(ok=True, answer="SECOND", **turn)
        self.turn_done.set()
        await self.close.wait()


async def _reply_cancel(running) -> list[str]:
    """``/cancel`` as a reply to the card; what Untether answers."""
    from tests.telegram_fakes import make_cfg
    from untether.telegram.commands.cancel import handle_cancel
    from untether.telegram.types import TelegramIncomingMessage

    transport = FakeTransport()
    message = TelegramIncomingMessage(
        transport="telegram",
        chat_id=123,
        message_id=40,
        text="/cancel",
        reply_to_message_id=_CARD.message_id,
        reply_to_text="queued",
        sender_id=123,
    )
    await handle_cancel(make_cfg(transport), message, running)
    return [c["message"].text for c in transport.send_calls]


async def _tap_cancel(
    running, message_id: int = _CARD.message_id, scheduler=None
) -> str:
    from tests.telegram_fakes import make_cfg
    from untether.telegram.commands.cancel import handle_callback_cancel
    from untether.telegram.types import TelegramCallbackQuery

    cfg = make_cfg(FakeTransport())
    query = TelegramCallbackQuery(
        transport="telegram",
        chat_id=123,
        message_id=message_id,
        callback_query_id=f"cb-{message_id}",
        data="untether:cancel",
        sender_id=123,
    )
    await handle_callback_cancel(cfg, query, running, scheduler)
    return cfg.bot.callback_calls[-1]["text"]


async def _with_followup(runner, transport, drive) -> dict:
    running: dict = {}
    cfg = rb.ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )
    rb.register_followup_anchor(
        "uuid-card",
        session_id="sid-card",
        reply_to=MessageRef(channel_id=123, message_id=11),
        placeholder=_CARD,
        engine=runner.engine,
    )
    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            tg.start_soon(drive, running)
            await rb.handle_message(
                cfg,
                runner=runner,
                incoming=rb.IncomingMessage(channel_id=123, message_id=10, text="go"),
                resume_token=None,
                running_tasks=running,
            )
    return running


@pytest.mark.parametrize("paced", [True, False])
@pytest.mark.parametrize("engine", ["claude", "codex", "antigravity"])
async def test_a_followups_cancel_button_works_before_its_card_is_edited(
    engine: str, paced: bool
) -> None:
    """The scheduler has let go of the "queued" card when the turn starts. Its
    edit waits on Telegram's pacing, or (no tool yet) isn't due for 5 s."""
    runner, transport = _FollowupRunner(engine, action=paced), _PacedTransport()

    async def drive(running) -> None:
        await runner.opened.wait()
        if paced:
            await transport.editing.wait()
        assert len(rb.unique_running_tasks(running)) == 1  # /new sees one run
        assert await _tap_cancel(running) == "cancelling..."
        assert running[_CARD].cancel_requested.is_set()
        transport.paced.set()

    assert await _with_followup(runner, transport, drive) == {}
    shown = [c["message"].text for c in (*transport.edit_calls, *transport.send_calls)]
    assert any("cancelled" in text for text in shown)
    assert not any("SECOND" in text for text in shown)


def _next_turn_is(monkeypatch, engine: str, command_uuid: str | None) -> None:
    """What the engine's backend says is next (the runner here is a fake)."""
    from untether.live_sessions import live_backend

    monkeypatch.setattr(
        type(live_backend(engine)),
        "followup_next",
        lambda _self, session_id, uuid: (
            (session_id, uuid) == ("sid-card", command_uuid)
        ),
    )


class _SlowAnswerTransport(FakeTransport):
    """The answer before the follow-up's takes a while to go out."""

    def __init__(self, needle: str) -> None:
        super().__init__()
        self.needle = needle
        self.sending, self.go = anyio.Event(), anyio.Event()

    async def _wait(self, message) -> None:
        if self.needle in message.text:
            self.sending.set()
            await self.go.wait()

    async def send(self, *, channel_id, message, options=None):
        await self._wait(message)
        return await super().send(
            channel_id=channel_id, message=message, options=options
        )

    async def edit(self, *, ref, message, wait=True):
        await self._wait(message)
        return await super().edit(ref=ref, message=message, wait=wait)


class _TwoFollowupsRunner(_FollowupRunner):
    """As its parent, with a wake turn between the answer and the follow-up."""

    async def run(self, prompt: str, resume: ResumeToken | None):
        from untether.events import EventFactory

        factory = EventFactory(self.engine)
        async for evt in super().run(prompt, resume):
            if getattr(evt, "phase", None) == "started" and evt.type == "turn":
                wake = {"turn": 2, "reason": "task_finished"}
                yield factory.turn_started(**wake)
                yield factory.turn_completed(ok=True, answer="WAKE", **wake)
                evt = replace(evt, turn=3)
            yield evt


@pytest.mark.parametrize("via", ["button", "reply"])
@pytest.mark.parametrize("before", ["FIRST", "WAKE"])
@pytest.mark.parametrize("engine", ["claude", "codex", "antigravity"])
async def test_1867_cancel_works_while_the_answer_before_is_sent(
    engine: str, before: str, via: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The follow-up is in the session, but its turn isn't open here yet."""
    _next_turn_is(monkeypatch, engine, "uuid-card")
    runner = (_FollowupRunner if before == "FIRST" else _TwoFollowupsRunner)(engine)
    transport = _SlowAnswerTransport(before)

    async def drive(running) -> None:
        await transport.sending.wait()
        try:
            assert _CARD not in running
            for again in ([], ["already stopping it."]):  # #1877: a second one says so
                if via == "button":
                    assert await _tap_cancel(running) == "cancelling..."
                else:
                    assert await _reply_cancel(running) == again
            assert not runner.opened.is_set()
            await anyio.sleep(0.05)
        finally:
            transport.go.set()

    assert await _with_followup(runner, transport, drive) == {}
    assert not runner.opened.is_set()  # its turn never started here
    shown = [c["message"].text for c in (*transport.edit_calls, *transport.send_calls)]
    answers = [text for text in shown if before in text]
    assert len(answers) == 1 and "cancelled" not in answers[0]
    (card,) = [c["message"] for c in transport.edit_calls if c["ref"] == _CARD]
    assert card.text.startswith("`cancelled`")
    assert not any("send it again" in text for text in shown)
    assert rb._FOLLOWUP_ANCHORS == {}
    assert "nothing is currently running" in await _tap_cancel({})


class AheadOfTheBridge:
    """*runner* read on while the bridge is busy, as Antigravity is with its
    gate plugin (``_iter_jsonl_events``' pump)."""

    def __init__(self, runner) -> None:
        self._runner = runner

    def __getattr__(self, name: str):
        return getattr(self._runner, name)

    async def run(self, prompt: str, resume: ResumeToken | None):
        import contextlib

        send, receive = anyio.create_memory_object_stream(64)

        async def pump() -> None:
            events = self._runner.run(prompt, resume)
            async with send, contextlib.aclosing(events):
                async for evt in events:
                    await send.send(evt)

        async with anyio.create_task_group() as tg:
            tg.start_soon(pump)
            async with receive:
                async for evt in receive:
                    yield evt
            tg.cancel_scope.cancel()


async def tap_in_the_gap(
    runner,
    token: ResumeToken,
    answer: str,
    *,
    gap: str = "sending",
    reported: str | None = None,
) -> None:
    """#1867 with an engine's real runner and process, and the scheduler: the
    follow-up is queued while ``answer`` goes out and cancelled from its card,
    once written, before Untether has read its turn's start. ``gap``: while that
    answer is still being sent, or once it is out. ``reported``: only after this
    log event, the engine's own turn start."""
    from structlog.testing import capture_logs

    from untether.live_followup import inject_live_followup
    from untether.scheduler import ThreadScheduler
    from untether.session_quarantine import get_quarantine_store

    transport = _SlowAnswerTransport(answer)
    running: dict = {}
    resumed: list[str] = []
    key = (123, _CARD.message_id)

    async def run_job(job) -> None:
        resumed.append(job.text)

    async def drive(scheduler: ThreadScheduler) -> None:
        await transport.sending.wait()
        await scheduler.enqueue_resume(123, 11, "B", token, progress_ref=_CARD)
        if gap == "sent":
            transport.go.set()
        while key in scheduler._queued_by_progress:
            if (offer := scheduler._injecting.get(key)) and offer.claimed:
                break
            await anyio.sleep(0.01)
        if gap == "sending":
            await anyio.sleep(0.3)  # the engine is on it, or done with it
        while reported and reported not in [e["event"] for e in logs]:
            await anyio.sleep(0.01)
        try:
            assert _CARD not in running
            for _ in range(2):
                text = await _tap_cancel(running, scheduler=scheduler)
                assert text == "cancelling..."
        finally:
            transport.go.set()

    with capture_logs() as logs, anyio.fail_after(25):
        async with anyio.create_task_group() as tg:
            scheduler = ThreadScheduler(
                task_group=tg, run_job=run_job, inject_job=inject_live_followup
            )
            tg.start_soon(drive, scheduler)
            await rb.handle_message(
                rb.ExecBridgeConfig(
                    transport=transport,
                    presenter=MarkdownPresenter(),
                    final_notify=False,
                ),
                runner=runner,
                incoming=rb.IncomingMessage(channel_id=123, message_id=10, text="A"),
                resume_token=None,
                running_tasks=running,
                on_thread_known=scheduler.note_thread_known,
            )
    assert resumed == []
    shown = [c["message"].text for c in (*transport.edit_calls, *transport.send_calls)]
    assert sum(answer in text for text in shown) == 1, shown
    (card,) = [c["message"].text for c in transport.edit_calls if c["ref"] == _CARD]
    assert card.startswith("`cancelled`")
    assert running == {} and rb._FOLLOWUP_ANCHORS == {}
    assert not get_quarantine_store().is_quarantined(token.engine, token.value)
    names = [e["event"] for e in logs]
    assert gap == "sent" or "live_turn.started" not in names
    assert not [n for n in names if n.endswith("died_unexpectedly")]


async def double_tap_while_running(
    runner, token: ResumeToken, answer: str, release=lambda: None
) -> None:
    """#1867: the follow-up still waits for the turn before it. The first tap
    drops it; the next ones, before and after the injector has noticed, must
    not stop that turn."""
    from untether.live_followup import inject_live_followup
    from untether.live_sessions import live_backend
    from untether.scheduler import ThreadScheduler

    transport, running, resumed = FakeTransport(), {}, []

    async def run_job(job) -> None:
        resumed.append(job.text)

    def texts() -> list[str]:
        calls = (*transport.edit_calls, *transport.send_calls)
        return [c["message"].text for c in calls]

    async def drive(scheduler: ThreadScheduler) -> None:
        while not any(t.resume for t in running.values()):
            await anyio.sleep(0.01)
        await scheduler.enqueue_resume(123, 11, "B", token, progress_ref=_CARD)
        while not rb._FOLLOWUP_ANCHORS:  # offered: it waits for the turn's end
            await anyio.sleep(0.01)
        taps = [await _tap_cancel(running, scheduler=scheduler) for _ in range(2)]
        while rb._FOLLOWUP_ANCHORS:  # until the injector has noticed
            await anyio.sleep(0.01)
        taps.append(await _tap_cancel(running, scheduler=scheduler))
        release()
        assert taps[0] == "dropped from queue."
        assert all("nothing is currently running" in tap for tap in taps[1:])
        assert not any(t.cancel_requested.is_set() for t in running.values())
        while not any(answer in text for text in texts()):
            await anyio.sleep(0.02)
        await live_backend(token.engine).close(token.value, "test")

    with anyio.fail_after(20):
        async with anyio.create_task_group() as tg:
            scheduler = ThreadScheduler(
                task_group=tg, run_job=run_job, inject_job=inject_live_followup
            )
            tg.start_soon(drive, scheduler)
            await rb.handle_message(
                rb.ExecBridgeConfig(
                    transport=transport,
                    presenter=MarkdownPresenter(),
                    final_notify=False,
                ),
                runner=runner,
                incoming=rb.IncomingMessage(channel_id=123, message_id=10, text="A"),
                resume_token=None,
                running_tasks=running,
                on_thread_known=scheduler.note_thread_known,
            )
    assert resumed == [] and not any("cancelled" in text for text in texts())


@pytest.mark.parametrize("engine", ["claude", "codex", "antigravity"])
async def test_1867_a_stale_card_never_cancels_a_later_turn(
    engine: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine gave up on the follow-up; its card and anchor are left."""
    rb.register_followup_anchor(
        "uuid-old",
        session_id="sid-card",
        reply_to=MessageRef(channel_id=123, message_id=11),
        placeholder=_CARD,
    )
    task = rb.RunningTask(resume=ResumeToken(engine=engine, value="sid-card"))
    running = {MessageRef(channel_id=123, message_id=5): task}
    try:
        for upcoming in ("uuid-later", None):
            _next_turn_is(monkeypatch, engine, upcoming)
            assert "nothing is currently running" in await _tap_cancel(running)
        assert not task.cancel_requested.is_set()
    finally:
        rb._FOLLOWUP_ANCHORS.clear()


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("next", True),
        ("a turn is open", False),
        ("its own turn is open", True),
        ("its own turn is over", False),
        ("given up", False),
        ("another one", False),
        ("not written", False),
    ],
)
@pytest.mark.parametrize("engine", ["claude", "codex", "antigravity"])
async def test_1867_what_each_engine_says_is_next(
    engine: str, case: str, expected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time
    from collections import deque
    from types import SimpleNamespace

    from untether.antigravity import live as agy_live
    from untether.live_sessions import live_backend
    from untether.runners import claude, codex_app_server

    long_ago = time.monotonic() - 10_000
    own = case.startswith("its own")
    uuids = {"another one": ["other"], "not written": []}.get(case, ["u"])
    uuids = [] if own else uuids  # the engine has taken it
    since = long_ago if case == "given up" else time.monotonic()
    is_open = case.endswith("turn is open")
    turn_uuid = "u" if own else "other"
    if engine == "claude":
        state = claude.ClaudeStreamState()
        state.completed_turns, state.turn_open = 1, is_open
        state.turn_command_uuid = turn_uuid  # Claude's stays after the turn
        state.awaiting_injected = dict.fromkeys(uuids, since)
        live = claude.LiveSession(session_id="sid", state=state, stdin=None)
        monkeypatch.setitem(claude._LIVE_SESSIONS, "sid", live)
    elif engine == "codex":
        wait = codex_app_server._StartWait(
            command_uuid=(uuids or ["u"])[0], text="B", sent=bool(uuids), at=since
        )
        state = SimpleNamespace(
            live_mode=True,
            thread_id="sid",
            turn_open=is_open,
            turn_command_uuid=turn_uuid if is_open else None,
            pending_start=None if own else wait,
        )
        monkeypatch.setitem(codex_app_server._RUNS_BY_THREAD, "sid", state)
    else:
        state = SimpleNamespace(
            session_id="sid",
            warm_turn_open=is_open,
            warm_turn_uuid=turn_uuid if is_open else None,
            warm_uuids=deque(uuids),
            warm_expired=0,
            warm_written_at=since,
        )
        entry = SimpleNamespace(state=state)
        monkeypatch.setattr(agy_live, "entry", lambda _sid: entry)
    assert live_backend(engine).followup_next("sid", "u") is expected


@pytest.mark.parametrize("cancelled", [True, False])
@pytest.mark.parametrize("engine", ["claude", "codex", "antigravity"])
async def test_1867_a_write_that_fails_after_the_cancel_is_not_run_later(
    engine: str, cancelled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cancel stops the process while the follow-up is being written."""
    from untether.scheduler import ThreadScheduler

    _next_turn_is(monkeypatch, engine, "uuid-card")
    ran: list[str] = []
    claimed, dead = anyio.Event(), anyio.Event()
    runner, transport = _FollowupRunner(engine), _SlowAnswerTransport("FIRST")
    key = (123, _CARD.message_id)

    async def run_job(job) -> None:
        ran.append(job.text)

    async def inject(job, *, cancel) -> bool:
        assert cancel.claim()
        claimed.set()
        await dead.wait()
        rb.settle_followup_anchor("uuid-card", written=False)
        return False

    async with anyio.create_task_group() as tg:
        scheduler = ThreadScheduler(task_group=tg, run_job=run_job, inject_job=inject)

        async def drive(running) -> None:
            await transport.sending.wait()
            token = ResumeToken(engine=engine, value="sid-card")
            await scheduler.enqueue_resume(123, 11, "B", token, progress_ref=_CARD)
            await claimed.wait()
            if cancelled:
                for _ in range(2):
                    text = await _tap_cancel(running, scheduler=scheduler)
                    assert text == "cancelling..."
            dead.set()
            while key in scheduler._queued_by_progress:
                await anyio.sleep(0.01)
            transport.go.set()
            runner.finish.set()
            runner.close.set()

        await _with_followup(runner, transport, drive)
    assert ran == ([] if cancelled else ["B"])
    if cancelled:
        (card,) = [c["message"] for c in transport.edit_calls if c["ref"] == _CARD]
        assert card.text.startswith("`cancelled`")


@pytest.mark.parametrize("carded", [True, False], ids=["card", "still queued"])
@pytest.mark.parametrize("engine", ["claude", "codex", "antigravity"])
async def test_1867_an_answered_followups_card_never_stops_the_next_turn(
    engine: str, carded: bool
) -> None:
    """Its answer is on the way out while the engine works on the next one."""
    runner = _FollowupRunner(engine, action=carded)
    transport = _SlowAnswerTransport("SECOND")

    async def drive(running) -> None:
        await runner.opened.wait()
        runner.finish.set()
        await transport.sending.wait()
        try:
            assert _CARD not in running and running
            for _ in range(2):
                assert "nothing is currently running" in await _tap_cancel(running)
            assert not any(t.cancel_requested.is_set() for t in running.values())
        finally:
            transport.go.set()
        await runner.turn_done.wait()
        runner.close.set()

    assert await _with_followup(runner, transport, drive) == {}
    calls = (*transport.edit_calls, *transport.send_calls)
    assert sum("SECOND" in c["message"].text for c in calls) == 1


async def test_1867_a_card_created_late_is_not_registered_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The result comes in while the turn's first progress edit still waits
    (the timer's, which holds no events up); then the answer takes its time."""
    monkeypatch.setattr(rb, "_TURN_LAZY_PROGRESS_S", 0.0)
    answering, answered = anyio.Event(), anyio.Event()

    class Transport(_PacedTransport):
        async def _answer(self, message) -> None:
            if "SECOND" in message.text:
                answering.set()
                await answered.wait()

        async def send(self, *, channel_id, message, options=None):
            await self._answer(message)
            return await super().send(
                channel_id=channel_id, message=message, options=options
            )

        async def edit(self, *, ref, message, wait=True):
            await self._answer(message)
            return await super().edit(ref=ref, message=message, wait=wait)

    runner, transport = _FollowupRunner("claude", action=False), Transport()

    async def drive(running) -> None:
        await transport.editing.wait()
        assert _CARD in running
        runner.finish.set()
        while _CARD in running:  # until the result is in
            await anyio.sleep(0.01)
        transport.paced.set()
        await answering.wait()  # the late card is there now
        assert _CARD not in running
        answered.set()
        await runner.turn_done.wait()
        assert _CARD not in running
        runner.close.set()

    assert await _with_followup(runner, transport, drive) == {}


async def test_1869_a_live_turns_card_names_the_mode_it_is_held_to() -> None:
    from untether import arrival_mode

    arrival_mode.note_arrival(123, 11, {"claude": (None, "plan")})
    arrival_mode.set_note(123, 11, "Runs in plan mode, the mode it was sent in")
    runner, transport = _FollowupRunner("claude"), _PacedTransport()
    transport.paced.set()

    async def drive(running) -> None:
        await runner.opened.wait()
        while not any("Runs in plan mode" in t for t in shown()):
            await anyio.sleep(0.01)
        runner.finish.set()
        runner.close.set()

    def shown() -> list[str]:
        calls = (*transport.edit_calls, *transport.send_calls)
        return [c["message"].text for c in calls]

    assert await _with_followup(runner, transport, drive) == {}
    assert not any("Runs in plan mode" in t and "FIRST" in t for t in shown())
    assert not arrival_mode.waiting(123, 11)


async def test_a_followup_that_ends_before_its_card_is_edited_leaves_no_card() -> None:
    runner, transport = _FollowupRunner("codex"), _PacedTransport()

    async def drive(running) -> None:
        await transport.editing.wait()
        runner.finish.set()
        await anyio.sleep(0.1)
        transport.paced.set()
        await runner.turn_done.wait()
        # The session is still open, its answered follow-up isn't cancellable.
        assert _CARD not in running and running
        assert "nothing is currently running" in await _tap_cancel(running)
        assert not any(t.cancel_requested.is_set() for t in running.values())
        runner.close.set()

    assert await _with_followup(runner, transport, drive) == {}
    shown = [c["message"].text for c in (*transport.edit_calls, *transport.send_calls)]
    assert any("SECOND" in text for text in shown)


async def test_a_followup_card_that_fails_to_edit_moves_to_the_new_one() -> None:
    runner, transport = _FollowupRunner("claude"), _PacedTransport(lost=True)

    async def drive(running) -> None:
        await transport.editing.wait()
        before = set(running)
        transport.paced.set()
        while set(running) == before:
            await anyio.sleep(0.01)
        (new,) = set(running) - before
        assert _CARD not in running
        assert await _tap_cancel(running, new.message_id) == "cancelling..."

    assert await _with_followup(runner, transport, drive) == {}


async def test_a_followup_card_is_held_after_an_answer_tap() -> None:
    """#1738: a second quick tap where Approve was must not cancel."""
    from untether.telegram.tap_guard import note_card_tapped

    runner, transport = _FollowupRunner("codex"), _PacedTransport()

    async def drive(running) -> None:
        await transport.editing.wait()
        note_card_tapped(_CARD.channel_id, _CARD.message_id, "ia:approve:x")
        await _tap_cancel(running)
        assert not running[_CARD].cancel_requested.is_set()
        transport.paced.set()
        runner.finish.set()
        runner.close.set()

    assert await _with_followup(runner, transport, drive) == {}


# ── #1950: rapid background completions and finalised panel identity ────────


def _cl_init_1950() -> dict[str, Any]:
    return {"type": "system", "subtype": "init", "model": "claude-opus"}


def _cl_result_1950(answer: str = "ok") -> dict[str, Any]:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "duration_ms": 1000,
        "duration_api_ms": 900,
        "num_turns": 1,
        "result": answer,
        "total_cost_usd": 0.01,
    }


def _cl_tool_use_1950(
    name: str, tool_id: str, raw_input: dict[str, Any], *, msg_id: str = "msg_1"
) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {
            "id": msg_id,
            "role": "assistant",
            "model": "claude-opus",
            "content": [
                {"type": "tool_use", "id": tool_id, "name": name, "input": raw_input}
            ],
        },
    }


def _cl_tool_result_1950(tool_id: str) -> dict[str, Any]:
    return {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": tool_id, "content": "ok"}
            ],
        },
    }


def _cl_text_1950(msg_id: str, text: str) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {
            "id": msg_id,
            "role": "assistant",
            "model": "claude-opus",
            "content": [{"type": "text", "text": text}],
        },
    }


def _cl_started_1950(
    task_id: str,
    tool_use_id: str,
    desc: str,
    *,
    task_type: str = "local_bash",
) -> dict[str, Any]:
    obj: dict[str, Any] = {
        "type": "system",
        "subtype": "task_started",
        "task_id": task_id,
        "tool_use_id": tool_use_id,
        "description": desc,
        "is_backgrounded": True,
        "task_type": task_type,
    }
    if task_type == "local_agent":
        obj["subagent_type"] = "general-purpose"
        obj["spawn_depth"] = 1
    return obj


def _cl_updated_1950(task_id: str, status: str = "completed") -> dict[str, Any]:
    return {
        "type": "system",
        "subtype": "task_updated",
        "task_id": task_id,
        "patch": {"status": status, "end_time": 1790500249636},
    }


def _cl_snapshot_1950(*tasks: tuple[str, str, str]) -> dict[str, Any]:
    return {
        "type": "system",
        "subtype": "background_tasks_changed",
        "tasks": [
            {"task_id": tid, "task_type": ttype, "description": desc}
            for tid, ttype, desc in tasks
        ],
    }


def _cl_notification_1950(
    task_id: str, tool_use_id: str, status: str = "completed"
) -> dict[str, Any]:
    return {
        "type": "system",
        "subtype": "task_notification",
        "task_id": task_id,
        "tool_use_id": tool_use_id,
        "status": status,
        "output_file": "/tmp/x.output",
        "summary": "done",
    }


def _cl_followup_open_1950(cmd_uuid: str) -> list[Any]:
    import time

    return [
        lambda st: st.injected_commands.__setitem__(cmd_uuid, time.monotonic()),
        {"type": "command_lifecycle", "command_uuid": cmd_uuid, "state": "started"},
        _cl_init_1950(),
    ]


class _RealTranslateBridgeRunner:
    """Offline live runner driving real ``translate_claude_event`` and
    ``ClaudeStreamState`` directly into ``handle_message`` (no subprocesses)."""

    def __init__(self, frames: list[Any], *, session_id: str = "sess-1950") -> None:
        self.engine = "claude"
        self._frames = frames
        self._session_id = session_id
        self.state: Any = None

    def format_resume(self, token: ResumeToken) -> str:
        return f"`claude --resume {token.value}`"

    def is_resume_line(self, line: str) -> bool:
        return False

    def extract_resume(self, text: str | None) -> ResumeToken | None:
        return None

    async def run(self, prompt: str, resume: ResumeToken | None):
        import inspect
        import json

        from untether.runner import JsonlStreamState, publish_run_stream
        from untether.runners.claude import ClaudeStreamState, translate_claude_event
        from untether.schemas import claude as claude_schema

        state = ClaudeStreamState()
        state.live_mode = True
        self.state = state
        token = ResumeToken(engine="claude", value=self._session_id)
        stream = JsonlStreamState(expected_session=token, engine_state=state)
        publish_run_stream(stream, pid=None)
        for frame in self._frames:
            if callable(frame):
                res = frame(state)
                if inspect.isawaitable(res):
                    await res
                continue
            payload = {"session_id": self._session_id, **frame}
            msg = claude_schema.decode_stream_json_line(json.dumps(payload))
            for evt in translate_claude_event(
                msg, title="claude", state=state, factory=state.factory
            ):
                yield evt
            await anyio.lowlevel.checkpoint()


async def _run_bg_1950(
    frames: list[Any],
    *,
    anchors: dict[str, MessageRef] | None = None,
    transport: FakeTransport | None = None,
) -> tuple[FakeTransport, Any]:
    transport = FakeTransport() if transport is None else transport
    runner = _RealTranslateBridgeRunner(frames)
    for cmd_uuid, reply_to in (anchors or {}).items():
        rb.register_followup_anchor(
            cmd_uuid, session_id="sess-1950", reply_to=reply_to, placeholder=None
        )
    try:
        cfg = ExecBridgeConfig(
            transport=transport,
            presenter=MarkdownPresenter(),
            final_notify=False,
        )
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=1, message_id=10, text="go"),
            resume_token=None,
        )
    finally:
        rb._FOLLOWUP_ANCHORS.clear()
    return transport, runner.state


def _panel_text_1950(transport: FakeTransport, index: int = 0) -> str:
    panels = [
        c["ref"]
        for c in transport.send_calls
        if c["message"].text.startswith("⏳ background")
    ]
    ref = panels[index]
    edits = [c["message"].text for c in transport.edit_calls if c["ref"] == ref]
    return (
        edits[-1]
        if edits
        else next(c["message"].text for c in transport.send_calls if c["ref"] == ref)
    )


async def test_1950_rapid_completion_after_prior_batch_breaks_out_not_folded() -> None:
    """#1950: Batch 1 finishes on Panel 1 (breakouts=1, finalised). Turn 3
    launches a rapid background task that ends before Turn 3 finishes; the
    real runner defers it and its short wake turn pushes separately with its
    real heading, never folding into Panel 1."""
    followup_ref = MessageRef(channel_id=1, message_id=20)
    transport, state = await _run_bg_1950(
        [
            _cl_init_1950(),
            _cl_started_1950("a1", "toolu_a1", "sweep one", task_type="local_agent"),
            _cl_result_1950("FIRST"),
            _cl_updated_1950("a1"),
            _cl_notification_1950("a1", "toolu_a1"),
            _cl_init_1950(),
            _cl_result_1950("REPORT: " + "batch one findings. " * 20),
            *_cl_followup_open_1950("cmd-3"),
            _cl_tool_use_1950(
                "Bash",
                "toolu_b2",
                {"command": "pytest -q", "run_in_background": True},
                msg_id="msg_3_1",
            ),
            _cl_tool_result_1950("toolu_b2"),
            _cl_started_1950("b2", "toolu_b2", "quick tests"),
            _cl_snapshot_1950(),
            _cl_updated_1950("b2"),
            _cl_notification_1950("b2", "toolu_b2"),
            _cl_text_1950("msg_3_final", "Started quick tests in the background."),
            _cl_result_1950("Started quick tests in the background."),
            _cl_init_1950(),
            _cl_result_1950("All 12 tests passed."),
        ],
        anchors={"cmd-3": followup_ref},
    )

    panel = _panel_text_1950(transport)
    assert panel.startswith("✅ background task done")
    assert "All 12 tests passed." not in panel
    assert "💬" not in panel

    rapid = [
        c for c in transport.send_calls if "All 12 tests passed." in c["message"].text
    ]
    assert len(rapid) == 1
    assert rapid[0]["options"].notify is True
    assert rapid[0]["options"].reply_to == followup_ref
    assert "Background task finished — quick tests" in rapid[0]["message"].text
    assert "b2" in state.announced_task_ids


async def test_1950_rapid_completion_with_no_prior_panel_gets_task_heading() -> None:
    """#1950: even with no older status panel, a rapid background task that
    completed before Turn 1 ended gets its task-finished heading rather than
    ``Claude continued``."""
    transport, state = await _run_bg_1950(
        [
            _cl_init_1950(),
            _cl_tool_use_1950(
                "Agent",
                "toolu_b1",
                {"description": "quick audit", "run_in_background": True},
                msg_id="msg_1",
            ),
            _cl_tool_result_1950("toolu_b1"),
            _cl_started_1950("b1", "toolu_b1", "quick audit", task_type="local_agent"),
            _cl_snapshot_1950(),
            _cl_updated_1950("b1"),
            _cl_notification_1950("b1", "toolu_b1"),
            _cl_text_1950("msg_1_final", "Started audit."),
            _cl_result_1950("Started audit."),
            _cl_init_1950(),
            _cl_result_1950("Audit clean — 0 issues."),
        ],
    )

    assert not any(
        c["message"].text.startswith("⏳ background") for c in transport.send_calls
    )
    rapid = [c for c in transport.send_calls if "Audit clean" in c["message"].text]
    assert len(rapid) == 1
    assert rapid[0]["options"].notify is True
    assert rapid[0]["options"].reply_to == MessageRef(channel_id=1, message_id=10)
    assert "Background task finished — quick audit" in rapid[0]["message"].text
    assert "Claude continued" not in rapid[0]["message"].text
    assert "b1" in state.announced_task_ids


async def test_1950_revived_task_rapid_completion_after_finalised_panel_breaks_out() -> (
    None
):
    """#1950 x #801: reviving Batch 1's agent in Turn 3 where it completes
    before Turn 3 ends produces a notified ``(continued)`` finish, not a fold
    into Panel 1."""
    followup_ref = MessageRef(channel_id=1, message_id=21)
    transport, _ = await _run_bg_1950(
        [
            _cl_init_1950(),
            _cl_started_1950("a1", "toolu_a1", "sweep one", task_type="local_agent"),
            _cl_result_1950("FIRST"),
            _cl_updated_1950("a1"),
            _cl_notification_1950("a1", "toolu_a1"),
            _cl_init_1950(),
            _cl_result_1950("Batch one done."),
            *_cl_followup_open_1950("cmd-3"),
            _cl_started_1950("a1", "toolu_a2", "sweep one", task_type="local_agent"),
            _cl_snapshot_1950(),
            _cl_updated_1950("a1"),
            _cl_result_1950("Sent it back to recheck."),
            _cl_init_1950(),
            _cl_result_1950("Recheck passed."),
        ],
        anchors={"cmd-3": followup_ref},
    )

    assert "Recheck passed." not in _panel_text_1950(transport)
    rapid = [c for c in transport.send_calls if "Recheck passed." in c["message"].text]
    assert len(rapid) == 1
    assert rapid[0]["options"].notify is True
    assert rapid[0]["options"].reply_to == followup_ref
    assert (
        "Background task finished — sweep one (continued)" in rapid[0]["message"].text
    )


async def test_1950_multiple_rapid_tasks_carry_once_and_later_noop_folds_under_785() -> (
    None
):
    """#1950: several rapid tasks completing in Turn 3 carry together once into
    Turn 4 with their multi-task heading; Turn 5's short ``unknown`` no-op gets
    no second heading and folds silently into Panel 1 (#785)."""
    followup_ref = MessageRef(channel_id=1, message_id=22)
    transport, state = await _run_bg_1950(
        [
            _cl_init_1950(),
            _cl_started_1950("a1", "toolu_a1", "batch one"),
            _cl_result_1950("FIRST"),
            _cl_updated_1950("a1"),
            _cl_notification_1950("a1", "toolu_a1"),
            _cl_init_1950(),
            _cl_result_1950("Batch one done."),
            *_cl_followup_open_1950("cmd-3"),
            _cl_tool_use_1950(
                "Bash",
                "toolu_b2",
                {"command": "ruff check", "run_in_background": True},
                msg_id="msg_3_1",
            ),
            _cl_tool_result_1950("toolu_b2"),
            _cl_started_1950("b2", "toolu_b2", "lint"),
            _cl_started_1950("b3", "toolu_b3", "typecheck"),
            _cl_snapshot_1950(),
            _cl_updated_1950("b2"),
            _cl_updated_1950("b3"),
            _cl_text_1950("msg_3_final", "Started lint and typecheck."),
            _cl_result_1950("Started lint and typecheck."),
            _cl_init_1950(),
            _cl_result_1950("Quick check finished."),
            _cl_init_1950(),
            _cl_result_1950("Nothing else to add."),
        ],
        anchors={"cmd-3": followup_ref},
    )

    panel = _panel_text_1950(transport)
    assert "Quick check finished." not in panel
    rapid = [
        c for c in transport.send_calls if "Quick check finished." in c["message"].text
    ]
    assert len(rapid) == 1
    assert rapid[0]["options"].notify is True
    assert rapid[0]["options"].reply_to == followup_ref
    assert "2 background tasks finished — lint · typecheck" in rapid[0]["message"].text
    assert {"b2", "b3"} <= state.announced_task_ids

    # Turn 5: no second heading and the short no-op folds silently into Panel 1.
    assert not any(
        "Nothing else to add." in c["message"].text for c in transport.send_calls
    )
    assert "💬 Nothing else to add." in panel.splitlines()
    pushed = [c for c in transport.send_calls if c["options"].notify]
    assert len(pushed) == 2


async def test_1950_real_runner_explicit_repeat_notification_sends_only_first_push() -> (
    None
):
    """#1950: driven through real ``translate_claude_event`` (no hand-injected
    ``already_announced``), a rapid task breaking out in Turn 4 marks itself
    announced in the runner so a later explicit idle ``task_notification`` turn
    arrives silent (never promoted by Batch 1's 0 breakouts, never folded onto
    Panel 1), while Batch 1's quiet panel still sends its owed done notice."""
    transport, state = await _run_bg_1950(
        [
            _cl_init_1950(),
            _cl_started_1950("a1", "toolu_a1", "batch one"),
            _cl_started_1950("a2", "toolu_a2", "batch one b"),
            _cl_result_1950("FIRST"),
            _cl_updated_1950("a1"),
            _cl_notification_1950("a1", "toolu_a1"),
            _cl_init_1950(),
            _cl_result_1950("a1 done, waiting on a2."),
            _cl_updated_1950("a2"),
            *_cl_followup_open_1950("cmd-3"),
            _cl_tool_use_1950(
                "Bash",
                "toolu_b2",
                {"command": "pytest -q", "run_in_background": True},
                msg_id="msg_3_1",
            ),
            _cl_tool_result_1950("toolu_b2"),
            _cl_started_1950("b2", "toolu_b2", "quick tests"),
            _cl_snapshot_1950(),
            _cl_updated_1950("b2"),
            _cl_text_1950("msg_3_final", "Started quick tests."),
            _cl_result_1950("Started quick tests."),
            # Turn 4: unnamed wake carries b2 and marks it announced in runner.
            _cl_init_1950(),
            _cl_result_1950("Quick tests passed."),
            # Turn 5: real explicit idle task_notification repeat for b2.
            _cl_notification_1950("b2", "toolu_b2"),
            _cl_init_1950(),
            _cl_result_1950("Quick tests finished (again)."),
        ],
    )

    panel = _panel_text_1950(transport)
    assert "Quick tests" not in panel
    assert "b2" in state.announced_task_ids

    first_rapid = [
        c for c in transport.send_calls if "Quick tests passed." in c["message"].text
    ]
    assert len(first_rapid) == 1
    assert first_rapid[0]["options"].notify is True
    assert "Background task finished — quick tests" in first_rapid[0]["message"].text

    repeat = [
        c
        for c in transport.send_calls
        if "Quick tests finished (again)." in c["message"].text
    ]
    assert len(repeat) == 1
    assert repeat[0]["options"].notify is False

    # Strictly two pushes total: Batch 2's first finish and Batch 1's quiet notice.
    pushed = [c for c in transport.send_calls if c["options"].notify]
    assert len(pushed) == 2
    assert any(c["message"].text == "✅ all 2 background tasks done" for c in pushed)


@pytest.mark.parametrize("delivery", ["carried", "notified"])
async def test_1950_noop_after_rapid_completion_preserves_785_one_buzz(
    delivery: str,
) -> None:
    """#1950 x #785: after a rapid task breaks out (either carried on an
    unnamed wake turn or opened by an explicit idle notification), a subsequent
    short ``unknown`` no-op folds silently into Panel 1 with no extra push."""
    frames: list[Any] = [
        _cl_init_1950(),
        _cl_started_1950("a1", "toolu_a1", "batch one"),
        _cl_result_1950("FIRST"),
        _cl_updated_1950("a1"),
        _cl_notification_1950("a1", "toolu_a1"),
        _cl_init_1950(),
        _cl_result_1950("REPORT: " + "batch one findings. " * 20),
        *_cl_followup_open_1950("cmd-3"),
        _cl_tool_use_1950(
            "Bash",
            "toolu_b2",
            {"command": "pytest -q", "run_in_background": True},
            msg_id="msg_3_1",
        ),
        _cl_tool_result_1950("toolu_b2"),
        _cl_started_1950("b2", "toolu_b2", "quick tests"),
        _cl_snapshot_1950(),
        _cl_updated_1950("b2"),
        _cl_text_1950("msg_3_final", "Started quick tests."),
        _cl_result_1950("Started quick tests."),
    ]
    if delivery == "notified":
        frames.append(_cl_notification_1950("b2", "toolu_b2"))
    frames.extend(
        [
            _cl_init_1950(),
            _cl_result_1950("Quick tests passed."),
            _cl_init_1950(),
            _cl_result_1950("Nothing else to report."),
        ]
    )

    transport, _ = await _run_bg_1950(frames)

    assert not any(
        "Nothing else to report." in c["message"].text for c in transport.send_calls
    )
    assert "💬 Nothing else to report." in _panel_text_1950(transport).splitlines()
    pushed = [c for c in transport.send_calls if c["options"].notify]
    assert len(pushed) == 2
    assert "REPORT:" in pushed[0]["message"].text
    assert "Background task finished — quick tests" in pushed[1]["message"].text


async def test_1950_intentional_noop_within_real_batch_still_folds() -> None:
    """#785/#1950: within one real batch, an intentional ``unknown`` no-op turn
    after the report still folds silently into that panel — preserving the
    one-notification rule."""
    transport, _ = await _run_bg_1950(
        [
            _cl_init_1950(),
            _cl_started_1950("a1", "toolu_a1", "sweep one"),
            _cl_result_1950("FIRST"),
            _cl_updated_1950("a1"),
            _cl_notification_1950("a1", "toolu_a1"),
            _cl_init_1950(),
            _cl_result_1950("REPORT: " + "batch one findings. " * 20),
            _cl_init_1950(),
            _cl_result_1950("I already posted its output above; nothing new."),
        ],
    )

    assert not any("nothing new." in c["message"].text for c in transport.send_calls)
    assert (
        "💬 I already posted its output above; nothing new."
        in _panel_text_1950(transport).splitlines()
    )
    pushed = [c for c in transport.send_calls if c["options"].notify]
    assert len(pushed) == 1
    assert "REPORT:" in pushed[0]["message"].text


async def test_1950_batch_three_panel_still_folds_own_noop_after_earlier_rapid_batch() -> (
    None
):
    """After Batch 1 (Panel 1) and Batch 2 (rapid unpanelled), Batch 3 opens
    Panel 2 — its own post-report no-op still folds into Panel 2."""
    transport, _ = await _run_bg_1950(
        [
            _cl_init_1950(),
            _cl_started_1950("a1", "toolu_a1", "batch one"),
            _cl_result_1950("FIRST"),
            _cl_updated_1950("a1"),
            _cl_notification_1950("a1", "toolu_a1"),
            _cl_init_1950(),
            _cl_result_1950("Batch one done."),
            *_cl_followup_open_1950("cmd-3"),
            _cl_started_1950("b2", "toolu_b2", "rapid two"),
            _cl_snapshot_1950(),
            _cl_updated_1950("b2"),
            _cl_result_1950("Started rapid two."),
            _cl_init_1950(),
            _cl_result_1950("Rapid two done."),
            *_cl_followup_open_1950("cmd-5"),
            _cl_started_1950("c3", "toolu_c3", "batch three"),
            _cl_result_1950("Started batch three."),
            _cl_updated_1950("c3"),
            _cl_notification_1950("c3", "toolu_c3"),
            _cl_init_1950(),
            _cl_result_1950("Batch three done."),
            _cl_init_1950(),
            _cl_result_1950("Nothing new for batch three."),
        ],
    )

    assert not any(
        "Nothing new for batch three." in c["message"].text
        for c in transport.send_calls
    )
    assert (
        "💬 Nothing new for batch three."
        in _panel_text_1950(transport, index=1).splitlines()
    )


async def test_1950_quiet_panel_rapid_push_then_unknown_noop_preserves_quiet_notice_and_next_finish() -> (
    None
):
    """#1950 x #785: quiet older finalised panel (0 breakouts, owes completion
    notice), then a rapid unpanelled task pushes, then a short unattributed
    ``unknown`` no-op arrives — must NOT push a second notification or cancel
    the old quiet panel's owed notice, and must NOT suppress a subsequent
    unrelated rapid first finish."""
    transport, _ = await _run_bg_1950(
        [
            _cl_init_1950(),
            _cl_started_1950("a1", "toolu_a1", "batch one"),
            _cl_started_1950("a2", "toolu_a2", "batch one b"),
            _cl_result_1950("FIRST"),
            _cl_updated_1950("a1"),
            _cl_notification_1950("a1", "toolu_a1"),
            _cl_init_1950(),
            _cl_result_1950("a1 done, waiting on a2."),
            _cl_updated_1950("a2"),
            # Turn 3: rapid b2 launches and ends; Panel 1 finalises quietly (0 breakouts).
            *_cl_followup_open_1950("cmd-3"),
            _cl_tool_use_1950(
                "Bash",
                "toolu_b2",
                {"command": "pytest -q", "run_in_background": True},
                msg_id="msg_3_1",
            ),
            _cl_tool_result_1950("toolu_b2"),
            _cl_started_1950("b2", "toolu_b2", "quick tests"),
            _cl_snapshot_1950(),
            _cl_updated_1950("b2"),
            _cl_text_1950("msg_3_final", "Started quick tests."),
            _cl_result_1950("Started quick tests."),
            # Turn 4: b2 breaks out and pushes.
            _cl_init_1950(),
            _cl_result_1950("Quick tests passed."),
            # Turn 5: unattributed short unknown no-op — must not buzz or cancel Panel 1 notice.
            _cl_init_1950(),
            _cl_result_1950("Nothing else to add."),
            # Turn 6/7: subsequent unrelated rapid first finish b3 must still push.
            *_cl_followup_open_1950("cmd-6"),
            _cl_started_1950("b3", "toolu_b3", "lint check"),
            _cl_snapshot_1950(),
            _cl_updated_1950("b3"),
            _cl_result_1950("Started lint check."),
            _cl_init_1950(),
            _cl_result_1950("Lint check clean."),
        ],
    )

    assert not any(
        "Nothing else to add." in c["message"].text for c in transport.send_calls
    )
    assert "💬 Nothing else to add." in _panel_text_1950(transport).splitlines()

    pushed = [c for c in transport.send_calls if c["options"].notify]
    assert len(pushed) == 3
    assert "Background task finished — quick tests" in pushed[0]["message"].text
    assert "Background task finished — lint check" in pushed[1]["message"].text
    assert pushed[2]["message"].text == "✅ all 2 background tasks done"


async def test_1950_quiet_panel_oversized_noop_fallback_does_not_repromote_push(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1950 x #785: in the quiet-older-panel + rapid-push + short ``unknown``
    no-op scenario, if the panel cannot fit the folded note (oversized),
    ``_fold_wake_turn`` marks ``ctx.notify = False`` and
    ``_promote_quiet_breakout`` must NOT re-promote it on raw
    ``target.breakouts == 0`` — delivering the fallback silently while keeping
    the quiet panel's owed notice and subsequent unrelated pushes intact."""
    import untether.background_status as bg_mod

    # Fits Turn 2's fold (~92 chars) so Panel 1 finalises with folds=1,
    # breakouts=0, but refuses Turn 5's additional ~95-char no-op note.
    monkeypatch.setattr(bg_mod, "STATUS_MAX_CHARS", 150)
    noop_text = (
        "Nothing else to add since the previous update — "
        "all checks are already accounted for above."
    )
    transport, _ = await _run_bg_1950(
        [
            _cl_init_1950(),
            _cl_started_1950("a1", "toolu_a1", "batch one"),
            _cl_started_1950("a2", "toolu_a2", "batch one b"),
            _cl_result_1950("FIRST"),
            _cl_updated_1950("a1"),
            _cl_notification_1950("a1", "toolu_a1"),
            _cl_init_1950(),
            _cl_result_1950("a1 done, waiting on a2."),
            _cl_updated_1950("a2"),
            # Turn 3: rapid b2 launches and ends; Panel 1 finalises quietly (0 breakouts).
            *_cl_followup_open_1950("cmd-3"),
            _cl_tool_use_1950(
                "Bash",
                "toolu_b2",
                {"command": "pytest -q", "run_in_background": True},
                msg_id="msg_3_1",
            ),
            _cl_tool_result_1950("toolu_b2"),
            _cl_started_1950("b2", "toolu_b2", "quick tests"),
            _cl_snapshot_1950(),
            _cl_updated_1950("b2"),
            _cl_text_1950("msg_3_final", "Started quick tests."),
            _cl_result_1950("Started quick tests."),
            # Turn 4: b2 breaks out and pushes.
            _cl_init_1950(),
            _cl_result_1950("Quick tests passed."),
            # Turn 5: short unknown no-op cannot fit in oversized Panel 1 -> delivered silently.
            _cl_init_1950(),
            _cl_result_1950(noop_text),
            # Turn 6/7: subsequent unrelated rapid first finish b3 must still push.
            *_cl_followup_open_1950("cmd-6"),
            _cl_started_1950("b3", "toolu_b3", "lint check"),
            _cl_snapshot_1950(),
            _cl_updated_1950("b3"),
            _cl_result_1950("Started lint check."),
            _cl_init_1950(),
            _cl_result_1950("Lint check clean."),
        ],
    )

    assert noop_text not in _panel_text_1950(transport)
    noop_msgs = [c for c in transport.send_calls if noop_text in c["message"].text]
    assert len(noop_msgs) == 1
    assert noop_msgs[0]["options"].notify is False

    pushed = [c for c in transport.send_calls if c["options"].notify]
    assert len(pushed) == 3
    assert "Background task finished — quick tests" in pushed[0]["message"].text
    assert "Background task finished — lint check" in pushed[1]["message"].text
    assert pushed[2]["message"].text == "✅ all 2 background tasks done"


async def test_1950_mixed_owned_and_foreign_turn_never_folds_but_credits_quiet_panel_push() -> (
    None
):
    """#1950 x #825: a mixed wake turn naming both an owned task from an older
    quiet finalised panel (a2) and a new rapid task outside it (b2) never folds
    onto Panel 1, breaks out notified, credits Panel 1 so no duplicate quiet
    done notice fires, and still lets a subsequent unrelated finish (b3) push."""
    transport, _ = await _run_bg_1950(
        [
            _cl_init_1950(),
            _cl_started_1950("a1", "toolu_a1", "batch one"),
            _cl_started_1950("a2", "toolu_a2", "batch one b"),
            _cl_result_1950("FIRST"),
            _cl_updated_1950("a1"),
            _cl_notification_1950("a1", "toolu_a1"),
            _cl_init_1950(),
            _cl_result_1950("a1 done, waiting on a2."),
            # Turn 3: both owned a2 and foreign rapid b2 finish after last request;
            # Panel 1 finalises with folds=1, breakouts=0; both carry into Turn 4.
            *_cl_followup_open_1950("cmd-3"),
            _cl_tool_use_1950(
                "Bash",
                "toolu_b2",
                {"command": "pytest -q", "run_in_background": True},
                msg_id="msg_3_1",
            ),
            _cl_tool_result_1950("toolu_b2"),
            _cl_started_1950("b2", "toolu_b2", "quick tests"),
            _cl_snapshot_1950(),
            _cl_updated_1950("a2"),
            _cl_updated_1950("b2"),
            _cl_text_1950("msg_3_final", "Started quick tests."),
            _cl_result_1950("Started quick tests."),
            # Turn 4: mixed [a2, b2] short wake turn — must break out and credit Panel 1.
            _cl_init_1950(),
            _cl_result_1950("Both batch one b and quick tests finished."),
            # Turn 5/6: subsequent unrelated rapid first finish b3 must still push.
            *_cl_followup_open_1950("cmd-5"),
            _cl_started_1950("b3", "toolu_b3", "lint check"),
            _cl_snapshot_1950(),
            _cl_updated_1950("b3"),
            _cl_result_1950("Started lint check."),
            _cl_init_1950(),
            _cl_result_1950("Lint check clean."),
        ],
    )

    panel = _panel_text_1950(transport)
    assert "quick tests" not in panel
    assert "Both batch one b" not in panel

    pushed = [c for c in transport.send_calls if c["options"].notify]
    assert len(pushed) == 2
    assert (
        "2 background tasks finished — batch one b · quick tests"
        in pushed[0]["message"].text
    )
    assert "Background task finished — lint check" in pushed[1]["message"].text
    assert not any(
        c["message"].text == "✅ all 2 background tasks done"
        for c in transport.send_calls
    )


async def test_1950_wake_reviving_pending_task_keeps_heading_and_opens_panel_for_revived_run() -> (
    None
):
    """#1950 (a) runner -> bridge: Turn 2 (followup) launches a rapid agent that
    finishes after Turn 2's last request; Turn 3's ``unknown`` wake revives the
    same id before replying with ``origin.kind == "task-notification"`` while
    the revived run stays live. Turn 3 keeps the original ``task_finished``
    heading and Turn 2's reply anchor, opens a live status panel for the
    revived run, and Turn 4 notifies separately when the revived run ends."""
    followup_ref = MessageRef(channel_id=1, message_id=20)
    transport, _ = await _run_bg_1950(
        [
            _cl_init_1950(),
            _cl_result_1950("FIRST"),
            # Turn 2 (followup): launches a1 and a1 finishes rapidly before reply ends.
            *_cl_followup_open_1950("cmd-2"),
            _cl_tool_use_1950(
                "Agent",
                "toolu_a1",
                {"description": "Research the thing", "run_in_background": True},
                msg_id="msg_2_1",
            ),
            _cl_tool_result_1950("toolu_a1"),
            _cl_started_1950(
                "a1", "toolu_a1", "Research the thing", task_type="local_agent"
            ),
            _cl_snapshot_1950(),
            _cl_updated_1950("a1"),
            _cl_text_1950("msg_2_final", "Started research."),
            _cl_result_1950("Started research."),
            # Turn 3 (unknown wake for a1 gen 0): revives a1 (stays live) and replies.
            _cl_init_1950(),
            _cl_tool_use_1950(
                "SendMessage",
                "toolu_a2",
                {"to": "a1"},
                msg_id="msg_3_1",
            ),
            _cl_tool_result_1950("toolu_a2"),
            _cl_started_1950(
                "a1", "toolu_a2", "Research the thing", task_type="local_agent"
            ),
            _cl_text_1950(
                "msg_3_final", "Initial findings in; sent agent back for follow-up."
            ),
            {
                **_cl_result_1950(
                    "Initial findings in; sent agent back for follow-up."
                ),
                "origin": {"kind": "task-notification"},
            },
            # Revived gen-1 run finishes later while idle and wakes Turn 4.
            _cl_updated_1950("a1"),
            _cl_notification_1950("a1", "toolu_a2"),
            _cl_init_1950(),
            {
                **_cl_result_1950("Follow-up research complete."),
                "origin": {"kind": "task-notification"},
            },
        ],
        anchors={"cmd-2": followup_ref},
    )

    assert any(
        c["message"].text.startswith("⏳ background") for c in transport.send_calls
    )
    pushed = [c for c in transport.send_calls if c["options"].notify]
    assert len(pushed) == 2
    assert "Background task finished — Research the thing" in pushed[0]["message"].text
    assert "(continued)" not in pushed[0]["message"].text
    assert pushed[0]["options"].reply_to == followup_ref
    assert (
        "Background task finished — Research the thing (continued)"
        in pushed[1]["message"].text
    )


def _capture_bg_manager_1950(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    created: list[Any] = []
    orig_init = rb.BackgroundStatusManager.__init__

    def _init(self: Any, *args: Any, **kwargs: Any) -> None:
        orig_init(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(rb.BackgroundStatusManager, "__init__", _init)
    return created


async def test_1950_two_task_gen0_quiet_panel_discharged_by_gen0_report_after_mid_turn_gen1_revival(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1950 (b) runner -> bridge: a two-task gen-0 panel finalises quietly
    (folds=1, breakouts=0); Turn 3 reports the last gen-0 finish visibly while
    reviving and finishing that same task at gen 1 during Turn 3. Turn 3 must
    credit the gen-0 panel via its reported generation (discharging the panel's
    quiet notice so close does not push again), while Turn 4's short gen-1
    report must not fold into the gen-0 panel."""
    managers = _capture_bg_manager_1950(monkeypatch)
    transport = FakeTransport()

    async def _finalise_gen0_panel(_state: Any) -> None:
        mgr = managers[-1]
        await mgr.poll_once()
        assert mgr.panel is not None and mgr.panel.finalised
        assert mgr.panel.breakouts == 0
        assert mgr.panel.owes_quiet_notice is True

    await _run_bg_1950(
        [
            _cl_init_1950(),
            _cl_started_1950("a1", "toolu_a1", "batch one", task_type="local_agent"),
            _cl_started_1950("a2", "toolu_a2", "batch one b", task_type="local_agent"),
            _cl_result_1950("FIRST"),
            # Turn 2: a1 finishes and folds quietly (Panel 1 folds=1, breakouts=0).
            _cl_updated_1950("a1"),
            _cl_notification_1950("a1", "toolu_a1"),
            _cl_init_1950(),
            _cl_result_1950("a1 done, waiting on a2."),
            # a2 finishes gen 0 while idle; Panel 1 finalises quietly at gen 0.
            _cl_updated_1950("a2"),
            _cl_notification_1950("a2", "toolu_a2"),
            _finalise_gen0_panel,
            # Turn 3: visible report for a2 gen 0, which also revives and ends a2 gen 1.
            _cl_init_1950(),
            _cl_tool_use_1950(
                "SendMessage",
                "toolu_a2_rev",
                {"to": "a2"},
                msg_id="msg_3_1",
            ),
            _cl_tool_result_1950("toolu_a2_rev"),
            _cl_started_1950(
                "a2", "toolu_a2_rev", "batch one b", task_type="local_agent"
            ),
            _cl_snapshot_1950(),
            _cl_updated_1950("a2"),
            _cl_text_1950("msg_3_final", "Batch one b completed; kicked off recheck."),
            {
                **_cl_result_1950("Batch one b completed; kicked off recheck."),
                "origin": {"kind": "task-notification"},
            },
            # Turn 4: short gen-1 report must break out (never fold into gen-0 panel).
            _cl_init_1950(),
            {
                **_cl_result_1950("Recheck passed."),
                "origin": {"kind": "task-notification"},
            },
        ],
        transport=transport,
    )

    assert "Recheck passed." not in _panel_text_1950(transport)
    pushed = [c for c in transport.send_calls if c["options"].notify]
    assert len(pushed) == 2
    assert "Background task finished — batch one b" in pushed[0]["message"].text
    assert "(continued)" not in pushed[0]["message"].text
    assert (
        "Background task finished — batch one b (continued)"
        in pushed[1]["message"].text
    )
    assert not any(
        c["message"].text == "✅ all 2 background tasks done"
        for c in transport.send_calls
    )


@pytest.mark.parametrize(
    "oversized_panel",
    [False, True],
    ids=["folds_silently", "oversized_silent_fallback"],
)
async def test_1950_true_gen1_report_never_folds_or_credits_quiet_gen0_panel(
    monkeypatch: pytest.MonkeyPatch,
    oversized_panel: bool,
) -> None:
    """#1950 (b) converse runner -> bridge: after a two-task gen-0 panel
    finalises quietly (0 breakouts), a followup revives and finishes a2 at
    gen 1. Turn 4's true gen-1 report must neither fold into nor credit the
    gen-0 panel, Turn 5's short unattributed ``unknown`` no-op stays silent
    (both when folded and on oversized-panel fallback without re-promotion),
    and session close still delivers Panel 1's owed quiet notice."""
    import untether.background_status as bg_mod

    if oversized_panel:
        monkeypatch.setattr(bg_mod, "STATUS_MAX_CHARS", 150)
    noop_text = (
        "Nothing else to add since the previous update — "
        "all checks are already accounted for above."
        if oversized_panel
        else "Nothing else to add."
    )
    managers = _capture_bg_manager_1950(monkeypatch)
    transport = FakeTransport()

    async def _finalise_gen0_panel(_state: Any) -> None:
        mgr = managers[-1]
        await mgr.poll_once()
        assert mgr.panel is not None and mgr.panel.finalised
        assert mgr.panel.breakouts == 0
        assert mgr.panel.owes_quiet_notice is True

    await _run_bg_1950(
        [
            _cl_init_1950(),
            _cl_started_1950("a1", "toolu_a1", "batch one", task_type="local_agent"),
            _cl_started_1950("a2", "toolu_a2", "batch one b", task_type="local_agent"),
            _cl_result_1950("FIRST"),
            _cl_updated_1950("a1"),
            _cl_notification_1950("a1", "toolu_a1"),
            _cl_init_1950(),
            _cl_result_1950("a1 done, waiting on a2."),
            _cl_updated_1950("a2"),
            _finalise_gen0_panel,
            # Turn 3 (followup): revives a2 and finishes gen 1 rapidly.
            *_cl_followup_open_1950("cmd-3"),
            _cl_started_1950(
                "a2", "toolu_a2_rev", "batch one b", task_type="local_agent"
            ),
            _cl_snapshot_1950(),
            _cl_updated_1950("a2"),
            _cl_result_1950("Asked a2 to recheck."),
            # Turn 4: true gen-1 report breaks out notified without crediting Panel 1.
            _cl_init_1950(),
            {
                **_cl_result_1950("Recheck clean."),
                "origin": {"kind": "task-notification"},
            },
            # Turn 5: unattributed short unknown no-op stays silent (no 2nd push).
            _cl_init_1950(),
            _cl_result_1950(noop_text),
        ],
        transport=transport,
    )

    panel = _panel_text_1950(transport)
    assert "Recheck clean." not in panel
    if oversized_panel:
        assert noop_text not in panel
        noop_msgs = [c for c in transport.send_calls if noop_text in c["message"].text]
        assert len(noop_msgs) == 1
        assert noop_msgs[0]["options"].notify is False
    else:
        assert f"💬 {noop_text}" in panel.splitlines()
    pushed = [c for c in transport.send_calls if c["options"].notify]
    assert len(pushed) == 2
    assert (
        "Background task finished — batch one b (continued)"
        in pushed[0]["message"].text
    )
    assert pushed[1]["message"].text == "✅ all 2 background tasks done"


async def test_1950_mixed_gen0_owned_and_gen1_revived_turn_never_folds_yet_credits_gen0_panel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1950 (b) mixed tasks runner -> bridge: a short wake turn reporting both
    owned ``a1`` (gen 0) and revived ``a2`` (gen 1, seen via ``#825`` after a
    collection ``Read``) must not fold onto the finalised gen-0 panel, yet must
    credit the gen-0 panel via ``a1`` so session close sends no duplicate quiet
    notice while a later short ``unknown`` no-op folds silently."""
    managers = _capture_bg_manager_1950(monkeypatch)
    transport = FakeTransport()

    async def _finalise_gen0_panel(_state: Any) -> None:
        mgr = managers[-1]
        await mgr.poll_once()
        assert mgr.panel is not None and mgr.panel.finalised
        assert mgr.panel.breakouts == 0
        assert mgr.panel.owes_quiet_notice is True

    await _run_bg_1950(
        [
            _cl_init_1950(),
            _cl_started_1950("a1", "toolu_a1", "batch one", task_type="local_agent"),
            _cl_started_1950("a2", "toolu_a2", "batch one b", task_type="local_agent"),
            _cl_result_1950("FIRST"),
            _cl_updated_1950("a2"),
            _cl_notification_1950("a2", "toolu_a2"),
            _cl_init_1950(),
            _cl_result_1950("a2 done, waiting on a1."),
            _cl_updated_1950("a1"),
            _cl_notification_1950("a1", "toolu_a1"),
            _finalise_gen0_panel,
            # Turn 3 opens for a1@0; a2 revives and finishes gen 1 before Read's
            # tool_result request, so Turn 3 reports [a1@0, a2@1] with 0 substantive tools.
            _cl_init_1950(),
            _cl_tool_use_1950(
                "Read",
                "toolu_rd",
                {"file_path": "/tmp/a1.out"},
                msg_id="msg_3_1",
            ),
            _cl_started_1950(
                "a2", "toolu_a2_rev", "batch one b", task_type="local_agent"
            ),
            _cl_updated_1950("a2"),
            _cl_tool_result_1950("toolu_rd"),
            _cl_text_1950("msg_3_final", "Both finished."),
            {
                **_cl_result_1950("Both finished."),
                "origin": {"kind": "task-notification"},
            },
            # Turn 4: short unattributed unknown no-op folds silently.
            _cl_init_1950(),
            _cl_result_1950("All set."),
        ],
        transport=transport,
    )

    panel = _panel_text_1950(transport)
    assert "Both finished." not in panel
    assert "💬 All set." in panel.splitlines()
    pushed = [c for c in transport.send_calls if c["options"].notify]
    assert len(pushed) == 1
    assert (
        "2 background tasks finished — batch one · batch one b (continued)"
        in pushed[0]["message"].text
    )
    assert not any(
        c["message"].text == "✅ all 2 background tasks done"
        for c in transport.send_calls
    )


async def test_1950_failed_panel_open_preserves_first_push_and_dedupes_repeat_by_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1950: an older finalised panel with 0 breakouts exists; task C starts
    and opening its panel fails (``send`` returns ``None``); a short ``unknown``
    turn folds silently into the old panel and the panel-open retry also fails;
    C finishes within the pairing window so the runner marks it
    ``already_announced``. C's first meaningful report starts ``notify=False``
    with no matching fold target, yet must still promote and push once; a
    repeat for ``(c1, 0)`` stays silent; revived ``(c1, 1)`` and unrelated
    ``(d1, 0)`` still get their first push; and the older quiet panel still
    delivers its owed ``✅ all 2 background tasks done`` notice."""
    managers = _capture_bg_manager_1950(monkeypatch)
    transport = FakeTransport()
    orig_send = transport.send
    panel_send_attempts = 0

    async def _send(*, channel_id: Any, message: Any, options: Any = None) -> Any:
        nonlocal panel_send_attempts
        if message.text.startswith("⏳ background"):
            panel_send_attempts += 1
            if panel_send_attempts >= 2:
                return None
        return await orig_send(channel_id=channel_id, message=message, options=options)

    monkeypatch.setattr(transport, "send", _send)

    async def _finalise_gen0_panel(_state: Any) -> None:
        mgr = managers[-1]
        await mgr.poll_once()
        assert mgr.panel is not None and mgr.panel.finalised
        assert mgr.panel.breakouts == 0
        assert mgr.panel.owes_quiet_notice is True

    await _run_bg_1950(
        [
            _cl_init_1950(),
            _cl_started_1950("a1", "toolu_a1", "batch one", task_type="local_agent"),
            _cl_started_1950("a2", "toolu_a2", "batch one b", task_type="local_agent"),
            _cl_result_1950("FIRST"),
            _cl_updated_1950("a1"),
            _cl_notification_1950("a1", "toolu_a1"),
            _cl_init_1950(),
            _cl_result_1950("a1 done, waiting on a2."),
            _cl_updated_1950("a2"),
            _finalise_gen0_panel,
            # Turn 3 (followup): starts live task C; opening Panel 2 fails (send -> None).
            *_cl_followup_open_1950("cmd-3"),
            _cl_started_1950("c1", "toolu_c1", "task C", task_type="local_agent"),
            _cl_result_1950("Started task C."),
            # Turn 4 (short unknown while C is live): folds silently into Panel 1; retry fails.
            _cl_init_1950(),
            _cl_result_1950("Still checking."),
            # C finishes within the 30 s pairing window -> paired with folded Turn 4.
            _cl_updated_1950("c1"),
            _cl_notification_1950("c1", "toolu_c1"),
            # Turn 5: C's first meaningful report starts notify=False -> must push!
            _cl_init_1950(),
            {
                **_cl_result_1950("REPORT: " + "task C findings. " * 25),
                "origin": {"kind": "task-notification"},
            },
            # Turn 6: duplicate notification for (c1, 0) must stay silent.
            _cl_notification_1950("c1", "toolu_c1"),
            _cl_init_1950(),
            {
                **_cl_result_1950("Duplicate summary of task C."),
                "origin": {"kind": "task-notification"},
            },
            # Turn 7/8/9: C revives to gen 1, panel open fails, Turn 8 folds silently,
            # C gen 1 pairs with Turn 8 -> Turn 9 for (c1, 1) must still push!
            *_cl_followup_open_1950("cmd-7"),
            _cl_started_1950("c1", "toolu_c2", "task C", task_type="local_agent"),
            _cl_result_1950("Resumed task C."),
            _cl_init_1950(),
            _cl_result_1950("Rechecking C."),
            _cl_updated_1950("c1"),
            _cl_notification_1950("c1", "toolu_c2"),
            _cl_init_1950(),
            {
                **_cl_result_1950("REPORT: " + "task C recheck findings. " * 25),
                "origin": {"kind": "task-notification"},
            },
            # Turn 10/11: unrelated task D still gets its first push cleanly.
            *_cl_followup_open_1950("cmd-10"),
            _cl_started_1950("d1", "toolu_d1", "task D", task_type="local_bash"),
            _cl_snapshot_1950(),
            _cl_updated_1950("d1"),
            _cl_result_1950("Started task D."),
            _cl_init_1950(),
            {
                **_cl_result_1950("Task D passed."),
                "origin": {"kind": "task-notification"},
            },
        ],
        transport=transport,
    )

    assert panel_send_attempts >= 3
    dup_msgs = [
        c
        for c in transport.send_calls
        if "Duplicate summary of task C." in c["message"].text
    ]
    assert len(dup_msgs) == 1
    assert dup_msgs[0]["options"].notify is False

    pushed = [c for c in transport.send_calls if c["options"].notify]
    assert len(pushed) == 4
    assert "Background task finished — task C" in pushed[0]["message"].text
    assert "(continued)" not in pushed[0]["message"].text
    assert "Background task finished — task C (continued)" in pushed[1]["message"].text
    assert "Background task finished — task D" in pushed[2]["message"].text
    assert pushed[3]["message"].text == "✅ all 2 background tasks done"


async def test_1950_genuinely_pushed_unknown_turn_paired_with_unpanelled_task_does_not_double_push(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1950 negative: when opening C's panel fails behind an older finalised
    panel (already pushed) and an ``unknown`` turn genuinely breaks out and
    pushes before C ends within the pairing window, C's subsequent
    ``already_announced`` notification turn must stay silent (no duplicate
    push)."""
    managers = _capture_bg_manager_1950(monkeypatch)
    transport = FakeTransport()
    orig_send = transport.send
    panel_send_attempts = 0

    async def _send(*, channel_id: Any, message: Any, options: Any = None) -> Any:
        nonlocal panel_send_attempts
        if message.text.startswith("⏳ background"):
            panel_send_attempts += 1
            if panel_send_attempts >= 2:
                return None
        return await orig_send(channel_id=channel_id, message=message, options=options)

    monkeypatch.setattr(transport, "send", _send)

    async def _finalise_panel(_state: Any) -> None:
        mgr = managers[-1]
        await mgr.poll_once()
        assert mgr.panel is not None and mgr.panel.finalised

    await _run_bg_1950(
        [
            _cl_init_1950(),
            _cl_started_1950("a1", "toolu_a1", "batch one", task_type="local_agent"),
            _cl_result_1950("FIRST"),
            _cl_updated_1950("a1"),
            _cl_notification_1950("a1", "toolu_a1"),
            _cl_init_1950(),
            _cl_result_1950("REPORT: " + "batch one findings. " * 25),
            _finalise_panel,
            # Turn 3 (followup): starts live C; panel open fails.
            *_cl_followup_open_1950("cmd-3"),
            _cl_started_1950("c1", "toolu_c1", "task C", task_type="local_agent"),
            _cl_result_1950("Started task C."),
            # Turn 4 (long unknown report): breaks out and GENUINELY PUSHES!
            _cl_init_1950(),
            _cl_result_1950("REPORT: " + "full answer for task C. " * 25),
            # C ends within 30 s -> paired with pushed Turn 4 (announced_turns=[4]).
            _cl_updated_1950("c1"),
            _cl_notification_1950("c1", "toolu_c1"),
            # Turn 5: C's already_announced repeat must stay silent (no 2nd push).
            _cl_init_1950(),
            {
                **_cl_result_1950("Restating task C result."),
                "origin": {"kind": "task-notification"},
            },
        ],
        transport=transport,
    )

    assert panel_send_attempts >= 2
    restate_msgs = [
        c
        for c in transport.send_calls
        if "Restating task C result." in c["message"].text
    ]
    assert len(restate_msgs) == 1
    assert restate_msgs[0]["options"].notify is False
    pushed = [c for c in transport.send_calls if c["options"].notify]
    assert len(pushed) == 2
    assert "Background task finished — batch one" in pushed[0]["message"].text
    assert "full answer for task C." in pushed[1]["message"].text


async def test_1950_snapshot_deferred_task_consumed_by_retro_wake_not_misattributed_to_later_turn() -> (
    None
):
    """#1950 runner -> bridge: Turn 1 starts A and B; Turn 1's snapshot drops A
    (deferred to ``pending_late_tasks``) while B stays live and opens Panel 1.
    In Turn 2's ``unknown`` wake, B also finishes so retro-attribution runs and
    consumes A alongside B, breaking out with both names. Turn 3's later
    unrelated ``unknown`` answer must render ``Claude continued`` rather than
    misattributing lingering task A."""
    transport, state = await _run_bg_1950(
        [
            _cl_init_1950(),
            _cl_started_1950("a1", "toolu_a1", "task A", task_type="local_bash"),
            _cl_started_1950("b1", "toolu_b1", "task B", task_type="local_bash"),
            _cl_snapshot_1950(("b1", "local_bash", "task B")),
            _cl_result_1950("Started A and B."),
            # Turn 2: unknown wake for A; B also finishes mid-turn.
            _cl_init_1950(),
            _cl_snapshot_1950(),
            _cl_updated_1950("b1"),
            _cl_text_1950("msg_2_final", "Both task A and task B completed."),
            {
                **_cl_result_1950("Both task A and task B completed."),
                "origin": {"kind": "task-notification"},
            },
            # Turn 3: later unrelated long unknown answer must NOT steal task A.
            _cl_init_1950(),
            _cl_result_1950("REPORT: " + "unrelated follow-up note. " * 25),
        ],
    )

    assert state.pending_late_tasks == []
    pushed = [c for c in transport.send_calls if c["options"].notify]
    assert len(pushed) == 2
    assert "2 background tasks finished — task A · task B" in pushed[0]["message"].text
    assert "Claude continued" in pushed[1]["message"].text
    assert "task A" not in pushed[1]["message"].text


async def test_1950_unpanelled_monitor_tick_stays_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1950: when opening a background panel fails, a live native ``Monitor``
    tick (``reason="monitor_event"``) with no owning panel must be delivered
    silently (``notify=False``) rather than promoted to a push by the
    unpanelled ``task_finished`` fallback."""
    transport = FakeTransport()
    orig_send = transport.send
    panel_send_attempts = 0

    async def _send(*, channel_id: Any, message: Any, options: Any = None) -> Any:
        nonlocal panel_send_attempts
        if message.text.startswith("⏳ background"):
            panel_send_attempts += 1
            return None
        return await orig_send(channel_id=channel_id, message=message, options=options)

    monkeypatch.setattr(transport, "send", _send)

    _, state = await _run_bg_1950(
        [
            _cl_init_1950(),
            _cl_tool_use_1950(
                "Monitor",
                "toolu_m",
                {"command": "tail -f x", "timeout_ms": 30000},
                msg_id="msg_1_1",
            ),
            _cl_snapshot_1950(("m1", "local_bash", "tick counter")),
            _cl_started_1950("m1", "toolu_m", "tick counter", task_type="local_bash"),
            _cl_result_1950("Watching."),
            _cl_init_1950(),
            _cl_result_1950("Monitor tick event."),
        ],
        transport=transport,
    )

    assert panel_send_attempts >= 1
    assert state.turn_reason == "monitor_event"
    tick_msgs = [
        c for c in transport.send_calls if "Monitor tick event." in c["message"].text
    ]
    assert len(tick_msgs) == 1
    assert "Monitor — tick counter" in tick_msgs[0]["message"].text
    assert tick_msgs[0]["options"].notify is False
    assert not any(c["options"].notify for c in transport.send_calls)


async def test_1950_pushed_task_long_repeat_while_new_panel_active_stays_silent_and_preserves_new_panel_push(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1950: task C finishes and pushes, then task D opens a new active panel
    (``breakouts == 0``), and a long (>300 char) duplicate ``task_finished``
    notification for already-pushed ``(c1, 0)`` cannot fold into Panel D. The
    repeat must still be delivered silently (``notify=False``), must not
    consume Panel D's breakout, and D's first meaningful report (even when
    paired with a silently folded ``unknown`` turn so it starts
    ``notify=False``) must push."""
    managers = _capture_bg_manager_1950(monkeypatch)
    transport = FakeTransport()

    async def _assert_d_panel_zero_breakouts(_state: Any) -> None:
        mgr = managers[-1]
        assert mgr.panel is not None and not mgr.panel.finalised
        assert "d1" in mgr.panel.tasks
        assert mgr.panel.breakouts == 0

    await _run_bg_1950(
        [
            # Turn 1: rapid task C finishes before Turn 1 closes.
            _cl_init_1950(),
            _cl_started_1950("c1", "toolu_c1", "task C", task_type="local_bash"),
            _cl_snapshot_1950(),
            _cl_updated_1950("c1"),
            _cl_result_1950("Started task C."),
            # Turn 2: C breaks out and pushes (records (c1, 0) as pushed).
            _cl_init_1950(),
            {
                **_cl_result_1950("Task C finished cleanly."),
                "origin": {"kind": "task-notification"},
            },
            # Turn 3 (followup): starts live task D -> opens active Panel D.
            *_cl_followup_open_1950("cmd-3"),
            _cl_started_1950("d1", "toolu_d1", "task D", task_type="local_agent"),
            _cl_result_1950("Started task D."),
            _assert_d_panel_zero_breakouts,
            # Turn 4: duplicate notification for (c1, 0) with >300 char answer
            # that cannot fold into active Panel D -> silent, no D breakout used.
            _cl_notification_1950("c1", "toolu_c1"),
            _cl_init_1950(),
            {
                **_cl_result_1950("REPEAT: " + "duplicate task C details. " * 20),
                "origin": {"kind": "task-notification"},
            },
            _assert_d_panel_zero_breakouts,
            # Turn 5: short unknown while D is live folds silently into Panel D.
            _cl_init_1950(),
            _cl_result_1950("Still checking D."),
            # D ends within pairing window -> paired with folded Turn 5.
            _cl_updated_1950("d1"),
            _cl_notification_1950("d1", "toolu_d1"),
            # Turn 6: D's first meaningful report starts notify=False -> must push.
            _cl_init_1950(),
            {
                **_cl_result_1950("REPORT: " + "task D findings. " * 25),
                "origin": {"kind": "task-notification"},
            },
        ],
        transport=transport,
    )

    repeat_msgs = [
        c
        for c in transport.send_calls
        if "duplicate task C details." in c["message"].text
    ]
    assert len(repeat_msgs) == 1
    assert repeat_msgs[0]["options"].notify is False

    pushed = [c for c in transport.send_calls if c["options"].notify]
    assert len(pushed) == 2
    assert "Background task finished — task C" in pushed[0]["message"].text
    assert "Background task finished — task D" in pushed[1]["message"].text
    assert managers[-1].panel is not None and managers[-1].panel.breakouts == 1
    assert not any("background task done" in c["message"].text for c in pushed)


async def test_1950_mixed_and_revived_quiet_task_finished_still_push_on_active_panel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1950: on an active panel with zero breakouts, the active-panel
    deduplication guard only suppresses a quiet ``task_finished`` turn when
    every reported ``(task_id, generation)`` has already pushed. A mixed turn
    naming already-pushed ``(c1, 0)`` plus fresh paired ``(d1, 0)`` must still
    promote and push, and a revived ``(c1, 1)`` paired with a folded turn on a
    later active panel must likewise promote and push."""
    managers = _capture_bg_manager_1950(monkeypatch)
    transport = FakeTransport()

    async def _assert_e_panel_zero_breakouts(_state: Any) -> None:
        mgr = managers[-1]
        assert mgr.panel is not None and not mgr.panel.finalised
        assert "e1" in mgr.panel.tasks
        assert mgr.panel.breakouts == 0

    await _run_bg_1950(
        [
            # Turn 1/2: task C gen 0 pushes once.
            _cl_init_1950(),
            _cl_started_1950("c1", "toolu_c1", "task C", task_type="local_bash"),
            _cl_snapshot_1950(),
            _cl_updated_1950("c1"),
            _cl_result_1950("Started task C."),
            _cl_init_1950(),
            {
                **_cl_result_1950("Task C finished cleanly."),
                "origin": {"kind": "task-notification"},
            },
            # Turn 3/4: task D opens active Panel D; short unknown folds silently;
            # D ends within pairing window so both c1 and d1 are announced.
            *_cl_followup_open_1950("cmd-3"),
            _cl_started_1950("d1", "toolu_d1", "task D", task_type="local_agent"),
            _cl_result_1950("Started task D."),
            _cl_init_1950(),
            _cl_result_1950("Still checking D."),
            _cl_updated_1950("d1"),
            _cl_notification_1950("c1", "toolu_c1"),
            _cl_notification_1950("d1", "toolu_d1"),
            # Turn 5: mixed quiet turn [(c1, 0), (d1, 0)] -> (d1, 0) is fresh, must push!
            _cl_init_1950(),
            {
                **_cl_result_1950("REPORT: " + "task D and task C summary. " * 25),
                "origin": {"kind": "task-notification"},
            },
            # Turn 6/7: Panel D finalised; new active Panel E starts with e1 and
            # revived c1 (gen 1); short unknown folds; c1@1 pairs with Turn 7.
            *_cl_followup_open_1950("cmd-6"),
            _cl_started_1950("e1", "toolu_e1", "task E", task_type="local_agent"),
            _cl_started_1950("c1", "toolu_c2", "task C", task_type="local_bash"),
            _cl_result_1950("Started task E and resumed task C."),
            _assert_e_panel_zero_breakouts,
            _cl_init_1950(),
            _cl_result_1950("Checking C recheck and E."),
            _cl_updated_1950("c1"),
            _cl_notification_1950("c1", "toolu_c2"),
            # Turn 8: quiet turn for revived (c1, 1) on active Panel E -> must push!
            _cl_init_1950(),
            {
                **_cl_result_1950("REPORT: " + "revived task C findings. " * 25),
                "origin": {"kind": "task-notification"},
            },
        ],
        transport=transport,
    )

    pushed = [c for c in transport.send_calls if c["options"].notify]
    assert len(pushed) == 3
    assert "Background task finished — task C" in pushed[0]["message"].text
    assert "(continued)" not in pushed[0]["message"].text
    assert "2 background tasks finished — task C · task D" in pushed[1]["message"].text
    assert "Background task finished — task C (continued)" in pushed[2]["message"].text
    assert managers[-1].panel is not None and managers[-1].panel.breakouts == 1


@pytest.mark.parametrize("unconfirmed", [False, True])
@pytest.mark.parametrize("with_progress", [False, True])
async def test_1950_failed_first_push_allows_retry_unless_send_unconfirmed(
    monkeypatch: pytest.MonkeyPatch,
    unconfirmed: bool,
    with_progress: bool,
) -> None:
    """#1950: when rapid task C's first pushed wake turn returns ``None`` from
    ``send_result_message``, a definitive failure (``pop_unconfirmed_send`` is
    ``False``) must not record ``(c1, 0)`` as pushed, so a subsequent long
    duplicate for C while active Panel D is live still gets its first push.
    When the lost send is ambiguous (``pop_unconfirmed_send`` is ``True``),
    push bookkeeping stays conservative so C's duplicate stays silent without
    consuming Panel D's breakout. Ambiguity is popped once (never double-popped
    even when a progress card triggers ``#1166`` lost-final editing)."""
    managers = _capture_bg_manager_1950(monkeypatch)
    transport = FakeTransport()
    orig_send = transport.send
    c_first_send_failed = False
    unconfirmed_pending = False
    pop_calls = 0

    async def _send(*, channel_id: Any, message: Any, options: Any = None) -> Any:
        nonlocal c_first_send_failed, unconfirmed_pending
        if (
            not c_first_send_failed
            and options is not None
            and options.notify
            and "Task C finished cleanly." in message.text
        ):
            c_first_send_failed = True
            unconfirmed_pending = unconfirmed
            return None
        return await orig_send(channel_id=channel_id, message=message, options=options)

    def _pop_unconfirmed(_channel_id: Any) -> bool:
        nonlocal unconfirmed_pending, pop_calls
        pop_calls += 1
        found = unconfirmed_pending
        unconfirmed_pending = False
        return found

    monkeypatch.setattr(transport, "send", _send)
    monkeypatch.setattr(
        transport, "pop_unconfirmed_send", _pop_unconfirmed, raising=False
    )

    async def _assert_d_panel_zero_breakouts(_state: Any) -> None:
        mgr = managers[-1]
        assert mgr.panel is not None and not mgr.panel.finalised
        assert "d1" in mgr.panel.tasks
        assert mgr.panel.breakouts == 0

    turn2_frames: list[Any] = [_cl_init_1950()]
    if with_progress:
        turn2_frames.extend(
            [
                _cl_tool_use_1950(
                    "Bash",
                    "toolu_b2",
                    {"command": "echo check"},
                    msg_id="msg_2_1",
                ),
                _cl_tool_result_1950("toolu_b2"),
                _cl_text_1950("msg_2_final", "Task C finished cleanly."),
            ]
        )
    turn2_frames.append(
        {
            **_cl_result_1950("Task C finished cleanly."),
            "origin": {"kind": "task-notification"},
        }
    )

    await _run_bg_1950(
        [
            # Turn 1: rapid task C ends unseen before Turn 1 closes.
            _cl_init_1950(),
            _cl_started_1950("c1", "toolu_c1", "task C", task_type="local_bash"),
            _cl_snapshot_1950(),
            _cl_updated_1950("c1"),
            _cl_result_1950("Started task C."),
            # Turn 2: C's first pushed wake turn returns None from transport.send.
            *turn2_frames,
            # Turn 3 (followup): task D opens active Panel D (breakouts=0).
            *_cl_followup_open_1950("cmd-3"),
            _cl_started_1950("d1", "toolu_d1", "task D", task_type="local_agent"),
            _cl_result_1950("Started task D."),
            _assert_d_panel_zero_breakouts,
            # Turn 4: long (>300 char) duplicate notification for (c1, 0) while D is active.
            _cl_notification_1950("c1", "toolu_c1"),
            _cl_init_1950(),
            {
                **_cl_result_1950("REPEAT: " + "duplicate task C details. " * 20),
                "origin": {"kind": "task-notification"},
            },
            # Whether C's duplicate pushed (unconfirmed=False) or stayed silent
            # (unconfirmed=True), active Panel D must keep breakouts == 0.
            _assert_d_panel_zero_breakouts,
            # Turn 5: short unknown while D is live folds silently into Panel D.
            _cl_init_1950(),
            _cl_result_1950("Still checking D."),
            # D ends within pairing window -> paired with folded Turn 5.
            _cl_updated_1950("d1"),
            _cl_notification_1950("d1", "toolu_d1"),
            # Turn 6: D's first meaningful report starts notify=False -> must push!
            _cl_init_1950(),
            {
                **_cl_result_1950("REPORT: " + "task D findings. " * 25),
                "origin": {"kind": "task-notification"},
            },
        ],
        transport=transport,
    )

    assert c_first_send_failed is True
    assert pop_calls == 1
    if with_progress:
        expected_notice = (
            rb._FINAL_UNCONFIRMED_NOTICE if unconfirmed else rb._FINAL_FAILED_NOTICE
        )
        assert any(expected_notice in c["message"].text for c in transport.edit_calls)

    repeat_msgs = [
        c
        for c in transport.send_calls
        if "duplicate task C details." in c["message"].text
    ]
    assert len(repeat_msgs) == 1
    assert "Background task finished — task C" in repeat_msgs[0]["message"].text
    assert repeat_msgs[0]["options"].notify is (not unconfirmed)

    d_msgs = [
        c for c in transport.send_calls if "task D findings." in c["message"].text
    ]
    assert len(d_msgs) == 1
    assert "Background task finished — task D" in d_msgs[0]["message"].text
    assert d_msgs[0]["options"].notify is True

    pushed = [c for c in transport.send_calls if c["options"].notify]
    if unconfirmed:
        assert pushed == d_msgs
    else:
        assert pushed == [repeat_msgs[0], d_msgs[0]]
    assert managers[-1].panel is not None and managers[-1].panel.breakouts == 1
    assert not any("background task done" in c["message"].text for c in pushed)


async def test_1950_failed_first_push_recovers_even_after_active_panel_already_pushed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1950: when rapid task C's first pushed turn definitively fails, then a
    two-task Panel D opens and task D1 pushes (so active Panel D already has
    ``breakouts == 1`` while D2 is still live), a long duplicate for foreign
    ``(c1, 0)`` still recovers its first push rather than being suppressed by
    Panel D's breakout — and a subsequent duplicate for ``(c1, 0)`` stays
    silent."""
    managers = _capture_bg_manager_1950(monkeypatch)
    transport = FakeTransport()
    orig_send = transport.send
    c_first_send_failed = False

    async def _send(*, channel_id: Any, message: Any, options: Any = None) -> Any:
        nonlocal c_first_send_failed
        if (
            not c_first_send_failed
            and options is not None
            and options.notify
            and "Task C finished cleanly." in message.text
        ):
            c_first_send_failed = True
            return None
        return await orig_send(channel_id=channel_id, message=message, options=options)

    monkeypatch.setattr(transport, "send", _send)

    async def _assert_d_panel_already_pushed(_state: Any) -> None:
        mgr = managers[-1]
        assert mgr.panel is not None and not mgr.panel.finalised
        assert mgr.panel.breakouts == 1

    await _run_bg_1950(
        [
            # Turn 1/2: rapid C's first push definitively fails.
            _cl_init_1950(),
            _cl_started_1950("c1", "toolu_c1", "task C", task_type="local_bash"),
            _cl_snapshot_1950(),
            _cl_updated_1950("c1"),
            _cl_result_1950("Started task C."),
            _cl_init_1950(),
            {
                **_cl_result_1950("Task C finished cleanly."),
                "origin": {"kind": "task-notification"},
            },
            # Turn 3: Panel D opens with D1 and D2.
            *_cl_followup_open_1950("cmd-3"),
            _cl_started_1950("d1", "toolu_d1", "task D1", task_type="local_agent"),
            _cl_started_1950("d2", "toolu_d2", "task D2", task_type="local_agent"),
            _cl_result_1950("Started D1 and D2."),
            # Turn 4: D1 finishes and pushes (Panel D active, breakouts == 1).
            _cl_updated_1950("d1"),
            _cl_notification_1950("d1", "toolu_d1"),
            _cl_init_1950(),
            {
                **_cl_result_1950("REPORT: " + "task D1 findings. " * 25),
                "origin": {"kind": "task-notification"},
            },
            _assert_d_panel_already_pushed,
            # Turn 5: long duplicate for foreign (c1, 0) must still recover its push!
            _cl_notification_1950("c1", "toolu_c1"),
            _cl_init_1950(),
            {
                **_cl_result_1950("REPEAT: " + "duplicate task C details. " * 20),
                "origin": {"kind": "task-notification"},
            },
            # Turn 6: a further duplicate for (c1, 0) is now deduped and silent.
            _cl_notification_1950("c1", "toolu_c1"),
            _cl_init_1950(),
            {
                **_cl_result_1950("REPEAT2: " + "second duplicate C. " * 20),
                "origin": {"kind": "task-notification"},
            },
        ],
        transport=transport,
    )

    assert c_first_send_failed is True
    pushed = [c for c in transport.send_calls if c["options"].notify]
    assert len(pushed) == 2
    assert "Background task finished — task D1" in pushed[0]["message"].text
    assert "Background task finished — task C" in pushed[1]["message"].text
    assert "duplicate task C details." in pushed[1]["message"].text
    second_dup = [
        c for c in transport.send_calls if "second duplicate C." in c["message"].text
    ]
    assert len(second_dup) == 1 and second_dup[0]["options"].notify is False
    assert managers[-1].panel is not None and managers[-1].panel.breakouts == 1
