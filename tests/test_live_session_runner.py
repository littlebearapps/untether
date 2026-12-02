"""#776 phase 02: the Claude runner keeps reading after the first result.

Drives a REAL ``ClaudeRunner`` (control-channel mode: argv, spawn, stdin
payload, msgspec decode, translation) against the protocol-speaking fake at
``tests/fake_clis/fake_claude_live.py``.
"""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path
from typing import Any

import anyio
import pytest
from structlog.testing import capture_logs

from tests import test_claude_hooks as h
from untether.model import CompletedEvent, ResumeToken, StartedEvent, TurnEvent
from untether.runners import claude as claude_mod
from untether.runners.claude import ENGINE, ClaudeRunner, write_user_message

pytestmark = pytest.mark.anyio

FAKE_CLI = Path(__file__).parent / "fake_clis" / "fake_claude_live.py"
SID = "fake-live-session"
_ENV = (
    "FAKE_CLAUDE_SCENARIO",
    "FAKE_CLAUDE_WAKE_S",
    "FAKE_CLAUDE_SESSION_ID",
    "FAKE_CLAUDE_TASK_END",
    "FAKE_CLAUDE_FOLLOWUP_DELAY_S",
    # #383
    "FAKE_CLAUDE_START_MODE",
    "FAKE_CLAUDE_REARM_ERROR",
    "FAKE_CLAUDE_NO_STATUS",
    "FAKE_CLAUDE_WAKE_AFTER_RESULT_S",
    "FAKE_CLAUDE_STDIN_LOG",
    # #751
    "FAKE_CLAUDE_INIT_PERMISSION_MODE",
    # #825
    "FAKE_CLAUDE_EXTRA_TURN",
    "FAKE_CLAUDE_LATE_UNSEEN",
    # #876
    "FAKE_CLAUDE_BG_PATCH",
    # #928
    "FAKE_CLAUDE_NO_QUERY_INIT",
    # #1449
    "FAKE_CLAUDE_RESUME_NO_QUERY",
)


class _LiveRunner(ClaudeRunner):
    def env(self, *, state: Any) -> dict[str, str] | None:
        base = super().env(state=state) or {}
        for key in _ENV:
            if key in os.environ:
                base[key] = os.environ[key]
        return base


def _runner() -> ClaudeRunner:
    return _LiveRunner(claude_cmd=str(FAKE_CLI), permission_mode="bypassPermissions")


async def _collect(
    scenario: str,
    *,
    until: int,
    resume: ResumeToken | None = None,
    on_event: Any = None,
    timeout: float = 15.0,
    runner: ClaudeRunner | None = None,
) -> list[Any]:
    """Run the fake scenario and collect events until ``until`` completions
    (the run's CompletedEvent counts as 1, each TurnEvent(completed) as 1)."""
    os.environ["FAKE_CLAUDE_SCENARIO"] = scenario
    runner = runner if runner is not None else _runner()
    events: list[Any] = []
    done = 0
    with anyio.fail_after(timeout):
        # Consume to the natural end, like the bridge does: once enough turns
        # completed, close the live session's stdin (graceful teardown, F3/F4)
        # and let the CLI exit.
        async for evt in runner.run("hello", resume):
            events.append(evt)
            if on_event is not None:
                await on_event(evt, runner)
            if isinstance(evt, CompletedEvent) or (
                isinstance(evt, TurnEvent) and evt.phase == "completed"
            ):
                done += 1
                if done == until:
                    stdin = claude_mod._SESSION_STDIN.get(SID)
                    if stdin is not None:
                        await stdin.aclose()
    return events


@pytest.fixture(autouse=True)
def _clean_env():
    yield
    for key in _ENV:
        os.environ.pop(key, None)


def _turns(events: list[Any]) -> list[TurnEvent]:
    return [e for e in events if isinstance(e, TurnEvent)]


async def test_bg_bash_wake_yields_turn_segment() -> None:
    with capture_logs() as logs:
        events = await _collect("bg_bash_wake", until=2)
    completed = [e for e in events if isinstance(e, CompletedEvent)]
    assert len(completed) == 1 and completed[0].answer == "waiting"
    turns = _turns(events)
    assert [t.phase for t in turns] == ["started", "completed"]
    assert turns[0].turn == 2 and turns[0].reason == "task_finished"
    assert turns[1].answer == "GOT: BG-FINISHED" and turns[1].ok is True
    # The run's CompletedEvent precedes the follow-up segment.
    assert events.index(completed[0]) < events.index(turns[0])
    assert not any(e["event"] == "runner.drop.jsonl_after_completed" for e in logs)


async def test_bg_agent_wake_actions_are_bracketed() -> None:
    events = await _collect("bg_agent_wake", until=2)
    start = next(e for e in events if isinstance(e, TurnEvent) and e.phase == "started")
    end = next(e for e in events if isinstance(e, TurnEvent) and e.phase == "completed")
    between = events[events.index(start) + 1 : events.index(end)]
    assert any(
        getattr(e, "action", None) and e.action.id == "toolu_read" for e in between
    )
    assert not any(isinstance(e, (StartedEvent, CompletedEvent)) for e in between)
    assert end.answer == "REPORT: all good"
    # Regression (dev bot, B-LIVE-2): the subagent's own events while the
    # parent idled opened a premature "unknown" turn.
    assert start.reason == "task_finished"
    assert len([t for t in _turns(events) if t.phase == "started"]) == 1
    assert not any(
        getattr(e, "action", None) and e.action.id == "toolu_sub" for e in between
    )


async def test_monitor_ticks_yield_one_segment_per_tick() -> None:
    events = await _collect("monitor_ticks", until=4)
    finals = [t for t in _turns(events) if t.phase == "completed"]
    assert [t.answer for t in finals] == ["TICK 1", "TICK 2", "TICK 3"]
    starts = [t for t in _turns(events) if t.phase == "started"]
    assert [t.reason for t in starts] == [
        "monitor_event",
        "monitor_event",
        "task_finished",
    ]


async def test_scheduled_wakeup_segment_reason() -> None:
    events = await _collect("scheduled_wakeup", until=2)
    start = next(t for t in _turns(events) if t.phase == "started")
    assert start.reason == "scheduled_wakeup"


async def test_followup_turn_attributed_by_command_uuid() -> None:
    cmd = str(uuid.uuid4())

    async def inject(evt: Any, runner: ClaudeRunner) -> None:
        if isinstance(evt, CompletedEvent):
            assert await write_user_message(SID, "second", command_uuid=cmd)

    events = await _collect("followup", until=2, on_event=inject)
    start, end = _turns(events)
    assert start.reason == "followup" and start.command_uuid == cmd
    assert end.answer == "ECHO: second" and end.command_uuid == cmd


async def test_815_followup_turn_carries_its_lead_time() -> None:
    """The real CLI announces a follow-up (``command_lifecycle{started}``)
    and sends no ``init``: a tool-free turn's first frame is its answer, so
    the turn opens late. The TurnEvent must say how long it had been running
    (the bridge times the header from it) — not ~0."""
    os.environ["FAKE_CLAUDE_FOLLOWUP_DELAY_S"] = "0.6"
    cmd = str(uuid.uuid4())

    async def inject(evt: Any, runner: ClaudeRunner) -> None:
        if isinstance(evt, CompletedEvent):
            assert await write_user_message(SID, "second", command_uuid=cmd)

    events = await _collect("followup", until=2, on_event=inject)
    start, end = _turns(events)
    assert start.reason == "followup" and start.command_uuid == cmd
    assert start.started_ago_s is not None and start.started_ago_s >= 0.5
    assert end.started_ago_s is None
    assert end.answer == "ECHO: second"


async def test_stdin_not_closed_at_first_result() -> None:
    seen: dict[str, Any] = {}

    async def probe(evt: Any, runner: ClaudeRunner) -> None:
        if isinstance(evt, CompletedEvent):
            seen["stdin_registered"] = SID in claude_mod._SESSION_STDIN

    events = await _collect("bg_bash_wake", until=2, on_event=probe)
    assert seen["stdin_registered"] is True
    assert any(isinstance(e, TurnEvent) for e in events)


async def test_live_sessions_kill_switch_restores_single_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from untether.settings import WatchdogSettings

    # Short idle timeout -> short legacy watchdog poll (timeout/20), so the
    # pre-#776 generator ends promptly after the CLI exits.
    settings = SimpleNamespace(
        watchdog=WatchdogSettings(live_sessions=False, post_result_idle_timeout=30)
    )
    monkeypatch.setattr(
        claude_mod, "load_settings_if_exists", lambda *a, **k: (settings, Path("x"))
    )
    os.environ["FAKE_CLAUDE_SCENARIO"] = "bg_bash_wake"
    runner = _runner()
    with anyio.fail_after(15):
        events = [evt async for evt in runner.run("hello", None)]
    assert not any(isinstance(e, TurnEvent) for e in events)
    assert isinstance(events[-1], CompletedEvent)


async def test_resume_guard_absorbs_stopped_notification_zero_turn_result() -> None:
    with capture_logs() as logs:
        events = await _collect(
            "resume_after_killed_task",
            until=1,
            resume=ResumeToken(engine=ENGINE, value=SID),
        )
    completed = [e for e in events if isinstance(e, CompletedEvent)]
    assert len(completed) == 1
    assert completed[0].answer == "4"  # the real answer, not the 0-turn result
    absorbed = [e for e in logs if e["event"] == "claude.resume_guard.absorbed"]
    assert len(absorbed) == 1 and absorbed[0]["total_cost_usd"] == 0.05


async def test_1449_resume_guard_absorbs_no_query_flush_after_stopped_replay() -> None:
    """#1449: on resume after a killed turn the CLI answers two queued task
    notifications before the user's prompt — the stopped replay (0-turn
    result) and a no-query result (``origin.kind`` task-notification). Neither
    is the answer: the run's one CompletedEvent must be the real turn's."""
    os.environ["FAKE_CLAUDE_RESUME_NO_QUERY"] = "1"
    with capture_logs() as logs:
        events = await _collect(
            "resume_after_killed_task",
            until=1,
            resume=ResumeToken(engine=ENGINE, value=SID),
        )
    completed = [e for e in events if isinstance(e, CompletedEvent)]
    assert len(completed) == 1
    assert completed[0].answer == "4"
    assert completed[0].usage["num_turns"] == 1
    absorbed = [e for e in logs if e["event"] == "claude.resume_guard.absorbed"]
    assert [e["no_query"] for e in absorbed] == [False, True]


def test_1449_absorb_predicate_keeps_genuine_empty_resume() -> None:
    """A 0-turn result that is not the CLI's no-query shape (no
    task-notification ``origin``) after the one stopped replay is still the
    #596 genuine empty result — never absorbed."""
    from untether.schemas import claude as claude_schema

    state = claude_mod.ClaudeStreamState()
    state.resumed = True
    state.stopped_notification_pre_output = True
    state.absorbed_results = 1

    def _res(origin: Any) -> Any:
        return claude_schema.StreamResultMessage(
            subtype="success",
            duration_ms=2,
            duration_api_ms=0,
            is_error=False,
            num_turns=0,
            session_id=SID,
            result="",
            origin=origin,
        )

    assert claude_mod._should_absorb_resume_result(
        _res({"kind": "task-notification"}), state
    )
    assert not claude_mod._should_absorb_resume_result(_res(None), state)
    assert not claude_mod._should_absorb_resume_result(_res({"kind": "user"}), state)
    state.resumed = False
    assert not claude_mod._should_absorb_resume_result(
        _res({"kind": "task-notification"}), state
    )


async def test_resume_guard_not_applied_to_fresh_runs() -> None:
    events = await _collect("resume_after_killed_task", until=1)
    completed = [e for e in events if isinstance(e, CompletedEvent)]
    assert completed[0].answer == "4"


async def test_inherited_fd_reader_stops_after_exit_drain() -> None:
    """#505 regression: a grandchild holding stdout must not wedge the
    reader now that it no longer stops at the first result."""
    os.environ["FAKE_CLAUDE_SCENARIO"] = "inherited_fd_after_exit"
    runner = _runner()
    started = time.monotonic()
    with anyio.fail_after(20):
        events = [evt async for evt in runner.run("hello", None)]
    assert isinstance(events[-1], CompletedEvent)
    assert time.monotonic() - started < 15
    assert runner.current_stream.stdout_held_after_exit is True


async def test_write_user_message_returns_false_without_live_stdin() -> None:
    assert await write_user_message("no-such-session", "x", command_uuid="u") is False


# ── #785: wake-turn attribution ─────────────────────────────────────────────


def _labels(turn: TurnEvent) -> list[str]:
    return list((turn.detail or {}).get("tasks", []))


async def test_wake_turn_opened_before_task_end_is_retro_attributed() -> None:
    """#785: the CLI opens the wake turn before any task event names the
    finished agent (it opens as ``unknown``); the task ends inside that turn,
    so the turn completes attributed to it. The notification's own turn that
    follows is flagged as already announced (the bridge doesn't push it)."""
    os.environ["FAKE_CLAUDE_TASK_END"] = "mid"
    events = await _collect("agent_wake_unknown_first", until=3)
    turns = _turns(events)
    assert [(t.phase, t.reason) for t in turns] == [
        ("started", "unknown"),
        ("completed", "task_finished"),
        ("started", "task_finished"),
        ("completed", "task_finished"),
    ]
    assert _labels(turns[1]) == ["bg a1"]
    assert turns[1].answer == "The sweep is back"
    assert not turns[1].detail.get("already_announced")
    # #795/#785: the attributed task and the turn that launched it (the run).
    assert turns[1].detail["task_ids"] == ["a1"]
    assert turns[1].detail["origin_turn"] == 1
    assert turns[2].detail["task_ids"] == ["a1"]
    assert turns[2].detail["origin_turn"] == 1
    assert _labels(turns[2]) == ["bg a1"]
    assert turns[2].detail.get("already_announced") is True
    assert turns[3].detail.get("already_announced") is True


async def test_task_end_just_after_unknown_turn_marks_next_turn_announced() -> None:
    """#785: the task ends a moment AFTER the unknown turn delivered — too
    late to relabel it, but the notification turn for the same task is the
    second buzz for one finish, so it is flagged as already announced."""
    os.environ["FAKE_CLAUDE_TASK_END"] = "after"
    events = await _collect("agent_wake_unknown_first", until=3)
    turns = _turns(events)
    assert [(t.phase, t.reason) for t in turns] == [
        ("started", "unknown"),
        ("completed", "unknown"),
        ("started", "task_finished"),
        ("completed", "task_finished"),
    ]
    assert _labels(turns[2]) == ["bg a1"]
    assert turns[2].detail.get("already_announced") is True


async def test_resumed_agent_second_finish_is_announced() -> None:
    """#801: the wake turn sends a finished agent back to work under the same
    task_id; its second finish opens a normal ``task_finished`` wake turn —
    not one suppressed as the already-announced first finish (#785)."""
    with capture_logs() as logs:
        events = await _collect("agent_resumed", until=3)
    turns = _turns(events)
    assert [(t.phase, t.reason) for t in turns] == [
        ("started", "task_finished"),
        ("completed", "task_finished"),
        ("started", "task_finished"),
        ("completed", "task_finished"),
    ]
    assert turns[1].answer == "I've sent it back to re-check, it's running now"
    # #892: the second finish says the agent continued — not a repeat.
    assert _labels(turns[0]) == ["bg a1"]
    assert _labels(turns[2]) == ["bg a1 (continued)"]
    assert not turns[2].detail.get("already_announced")
    assert turns[3].answer == "RECHECK DONE"
    revived = [e for e in logs if e["event"] == "claude.task.revived"]
    assert len(revived) == 1
    assert revived[0]["task_id"] == "a1"
    assert revived[0]["prior_status"] == "completed"


async def test_subagent_owned_notification_never_labels_a_turn() -> None:
    """#785: a subagent's own (foreground, ``owned_by_subagent``) task
    finishing while the parent idles must not attribute the next wake turn
    — it named the wrong task in the nsd evidence."""
    for mode in ("mid", "after"):
        os.environ["FAKE_CLAUDE_TASK_END"] = mode
        events = await _collect("agent_wake_unknown_first", until=3)
        for turn in _turns(events):
            assert "Inspect nested agents" not in _labels(turn), (mode, turn)


async def test_812_async_rewake_delivers_hook_rewake_turn() -> None:
    """An asyncRewake Stop hook exits 2 while the session idles with stdin
    open (P5-A): the CLI's self-started turn arrives as a ``hook_rewake``
    segment carrying the hook's event — no hook frame becomes an event."""
    with capture_logs() as logs:
        events = await _collect("async_rewake_idle", until=2)
    completed = [e for e in events if isinstance(e, CompletedEvent)]
    assert len(completed) == 1 and completed[0].answer == "DONE"
    turns = _turns(events)
    assert [t.phase for t in turns] == ["started", "completed"]
    assert turns[0].reason == "hook_rewake"
    assert turns[0].detail == {"hook": "Stop", "hook_event": "Stop"}
    assert turns[1].reason == "hook_rewake"
    assert turns[1].answer == "HOOK: finding: key leak"
    # Only the two answers' actions/turns — hook frames surface nothing.
    assert not any(
        getattr(getattr(e, "action", None), "title", "").startswith("hook")
        for e in events
    )
    started = [e for e in logs if e["event"] == "claude.turn.started"]
    assert [e["reason"] for e in started] == ["hook_rewake"]
    assert any(e["event"] == "claude.hook.rewake_signal" for e in logs)


async def test_828_bg_subagent_denial_never_labels_the_wake_turn() -> None:
    """#828: a background agent's sync PreToolUse denial while the parent
    idles is not an asyncRewake signal — the agent's wake turn stays
    ``unknown`` at open and is retro-attributed to the agent (#785)."""
    with capture_logs() as logs:
        events = await _collect("bg_agent_pretooluse_denial", until=2)
    turns = _turns(events)
    assert [(t.phase, t.reason) for t in turns] == [
        ("started", "unknown"),
        ("completed", "task_finished"),
    ]
    assert _labels(turns[1]) == ["bg a1"]
    names = [e["event"] for e in logs]
    assert "claude.turn.hook_rewake" not in names
    assert "claude.hook.rewake_signal" not in names
    (blocked,) = [e for e in logs if e["event"] == "claude.hook.blocking_exit"]
    assert blocked["hook_event"] == "PreToolUse" and blocked["turn_open"] is False
    assert blocked["started_turn"] == 2


async def test_923_subagent_async_rewake_while_idle_labels_hook_rewake() -> None:
    """#923: a background agent's asyncRewake hook starts and exits 2 while
    the parent idles (tagged with the next turn, so never "outlived"); the
    rewake turn the CLI opens right after it is still ``hook_rewake``."""
    with capture_logs() as logs:
        events = await _collect("bg_agent_async_rewake_idle", until=3)
    turns = _turns(events)
    assert [(t.phase, t.reason) for t in turns] == [
        ("started", "hook_rewake"),
        ("completed", "hook_rewake"),
        ("started", "task_finished"),
        ("completed", "task_finished"),
    ]
    assert turns[0].detail["hook_event"] == "PostToolUse"
    assert turns[0].detail["hook_started_idle"] is True
    names = [e["event"] for e in logs]
    assert "claude.hook.rewake_signal" not in names
    (blocked,) = [e for e in logs if e["event"] == "claude.hook.blocking_exit"]
    assert blocked["rewake_candidate"] is True and blocked["turn_open"] is False
    (attributed,) = [e for e in logs if e["event"] == "claude.turn.hook_rewake"]
    assert attributed["attributed"] == "open_idle"


# ── #825: a task finishing during another task's wake turn is named ──────


async def test_825_second_task_ending_in_wake_turn_is_named() -> None:
    with capture_logs() as logs:
        events = await _collect("two_tasks_one_wake_turn", until=2)
    turns = _turns(events)
    assert [(t.phase, t.reason) for t in turns] == [
        ("started", "task_finished"),
        ("completed", "task_finished"),
    ]
    assert _labels(turns[0]) == ["bg a1"]
    done = turns[1].detail
    assert done["tasks"] == ["bg a1", "bg a2"]
    assert done["task_ids"] == ["a1", "a2"]
    assert done["late_tasks"] == ["bg a2"]
    assert "already_announced" not in done
    (late,) = [e for e in logs if e["event"] == "claude.turn.late_tasks_attributed"]
    assert late["task_ids"] == ["a2"]


async def test_825_late_task_the_model_never_saw_labels_its_own_wake_turn() -> None:
    """R17-821: B ended after the turn's final message began (124 ms before
    the result, body "B is still running"). It must not be named in A's
    header; the CLI's later wake turn for B (opened ``unknown``, after an
    empty turn) gets B's task header instead of "Claude continued"."""
    os.environ["FAKE_CLAUDE_LATE_UNSEEN"] = "1"
    with capture_logs() as logs:
        events = await _collect("two_tasks_one_wake_turn", until=4)
    turns = _turns(events)
    assert [(t.phase, t.reason) for t in turns] == [
        ("started", "task_finished"),
        ("completed", "task_finished"),
        ("started", "unknown"),  # the CLI's empty no-query turn
        ("completed", "no_query"),  # #928
        ("started", "unknown"),
        ("completed", "task_finished"),
    ]
    a_done = turns[1].detail
    assert a_done["tasks"] == ["bg a1"]
    assert "late_tasks" not in a_done
    b_done = turns[5].detail
    assert turns[5].answer == "B printed its report."
    assert b_done["tasks"] == ["bg a2"]
    assert b_done["task_ids"] == ["a2"]
    assert b_done["retro_attributed"] is True
    assert "already_announced" not in b_done
    names = [e["event"] for e in logs]
    assert "claude.turn.late_tasks_attributed" not in names
    (deferred,) = [e for e in logs if e["event"] == "claude.turn.late_tasks_deferred"]
    assert deferred["task_ids"] == ["a2"]
    (carried,) = [e for e in logs if e["event"] == "claude.turn.late_tasks_carried"]
    assert carried["task_ids"] == ["a2"]


def test_825_seen_late_tasks_split_by_model_request() -> None:
    """Unit: a late task counts as seen only if a model request began after
    it ended; unseen ones are deferred, then expire or are dropped once
    announced."""
    from untether.runners.claude import (
        ClaudeStreamState,
        _seen_late_tasks,
        _take_pending_late_tasks,
    )
    from untether.schemas.claude import StreamResultMessage

    state = ClaudeStreamState()
    state.turn = 2
    state.turn_ended_tasks = [("a2", "B"), ("a3", "C"), ("a4", "D")]
    state.turn_model_requests = 3
    state.turn_ended_at_request = {"a2": 2, "a3": 3}  # a4: unknown → seen
    event = StreamResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id="s",
    )
    seen = _seen_late_tasks(state, event, {"task_ids": ["a1"]})
    assert seen == [("a2", "B"), ("a4", "D")]
    assert [t[:2] for t in state.pending_late_tasks] == [("a3", "C")]
    assert _take_pending_late_tasks(state) == [("a3", "C")]
    assert state.pending_late_tasks == []
    state.pending_late_tasks = [("a3", "C", 0.0)]  # far older than the carry
    assert _take_pending_late_tasks(state) == []
    import time

    state.pending_late_tasks = [("a3", "C", time.monotonic())]
    state.announced_task_ids.add("a3")
    assert _take_pending_late_tasks(state) == []


async def test_825_extra_cli_turn_for_late_task_is_already_announced() -> None:
    """When B's notification lands after A's turn, the CLI opens B's own turn —
    B was ended (and named) inside A's turn, so that repeat doesn't push."""
    os.environ["FAKE_CLAUDE_EXTRA_TURN"] = "1"
    events = await _collect("two_tasks_one_wake_turn", until=3)
    turns = _turns(events)
    assert [(t.phase, t.reason) for t in turns] == [
        ("started", "task_finished"),
        ("completed", "task_finished"),
        ("started", "task_finished"),
        ("completed", "task_finished"),
    ]
    assert turns[1].detail["late_tasks"] == ["bg a2"]
    for repeat in turns[2:]:
        assert repeat.detail["task_ids"] == ["a2"]
        assert repeat.detail.get("already_announced") is True


# ── #825/#876: a task the CLI moved to the background ───────────────────


@pytest.mark.parametrize(
    ("bg_patch", "source"), [("1", "task_updated"), ("0", "idle_notification")]
)
async def test_825_fg_task_moved_to_background_labels_its_wake_turn(
    bg_patch: str, source: str
) -> None:
    os.environ["FAKE_CLAUDE_BG_PATCH"] = bg_patch
    with capture_logs() as logs:
        events = await _collect("fg_task_backgrounded", until=2)
    turns = _turns(events)
    assert [(t.phase, t.reason) for t in turns] == [
        ("started", "task_finished"),
        ("completed", "task_finished"),
    ]
    assert _labels(turns[0]) == ["copy attempt"]
    assert turns[1].answer == "COPY DONE"
    (moved,) = [e for e in logs if e["event"] == "claude.task.backgrounded"]
    assert moved["task_id"] == "f1" and moved["source"] == source
    assert not any(e["event"] == "claude.turn.notification_ignored" for e in logs)


# ── #821: each result names the background agents active since the last ──


async def test_821_wake_turn_usage_reports_background_agents() -> None:
    """``multi_agent_acks``: turn 1 launches two agents; each finish produces
    an ``unknown`` turn (the agent ends mid-turn) and a restatement turn."""
    events = await _collect("multi_agent_acks", until=5)
    completed = [e for e in events if isinstance(e, CompletedEvent)]
    finals = [e for e in events if isinstance(e, TurnEvent) and e.phase == "completed"]
    usages = [completed[0].usage or {}] + [t.usage or {} for t in finals]
    shapes = [
        (
            (u.get("background") or {}).get("agents_live"),
            (u.get("background") or {}).get("agents_ended"),
        )
        if "background" in u
        else None
        for u in usages
    ]
    assert shapes == [(2, 0), (1, 1), (1, 0), (0, 1), None]
    assert completed[0].usage["background"]["since_s"] is None
    assert finals[0].usage["background"]["since_s"] is not None


# ── #816: a /continue run releases its session registries ──────────────────

_CONTINUE = ResumeToken(engine=ENGINE, value="", is_continue=True)


def _watchdog_settings(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> None:
    from types import SimpleNamespace

    from untether.settings import WatchdogSettings

    values = {
        "post_result_limbo_grace": 0.3,
        "post_result_idle_timeout": 30,
        **overrides,
    }
    watchdog = WatchdogSettings.model_construct(
        **{**WatchdogSettings().model_dump(), **values}
    )
    monkeypatch.setattr(
        claude_mod,
        "load_settings_if_exists",
        lambda *a, **k: (SimpleNamespace(watchdog=watchdog), Path("x")),
    )


def _fast_runner() -> ClaudeRunner:
    runner = _runner()
    # Slots dataclass: timing knobs must be set on the instance.
    runner._live_poll_s = 0.05
    runner._live_close_grace_s = 0.8
    runner._live_close_sigint_grace_s = 0.8
    return runner


async def _assert_session_released(sid: str) -> None:
    assert not claude_mod.is_session_alive(sid)
    assert sid not in claude_mod._SESSION_STDIN
    assert sid not in claude_mod._LIVE_SESSIONS
    assert sid not in claude_mod._SESSION_BG_STATE
    assert sid not in claude_mod._ACTIVE_RUNNERS
    assert await claude_mod.wait_for_session_handoff(sid, 0.5) == "free"


@pytest.fixture
def _fresh_registries():
    claude_mod._cleanup_session_registries(SID)
    yield
    claude_mod._cleanup_session_registries(SID)


@pytest.mark.usefixtures("_fresh_registries")
async def test_816_continue_run_idle_close_releases_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _watchdog_settings(monkeypatch)
    os.environ["FAKE_CLAUDE_SCENARIO"] = "followup"
    runner = _fast_runner()
    with capture_logs() as logs, anyio.fail_after(15):
        events = [evt async for evt in runner.run("hello", _CONTINUE)]
    assert isinstance(events[-1], CompletedEvent)
    assert events[-1].resume is not None and events[-1].resume.value == SID
    assert runner.current_stream.engine_state.live_close_reason == "idle_no_tasks"
    await _assert_session_released(SID)
    cleanups = [e for e in logs if e["event"] == "claude_runner.session_cleanup"]
    assert [e["session_id"] for e in cleanups] == [SID]


@pytest.mark.usefixtures("_fresh_registries")
async def test_816_continue_run_without_live_sessions_releases_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _watchdog_settings(monkeypatch, live_sessions=False)
    os.environ["FAKE_CLAUDE_SCENARIO"] = "followup"
    runner = _fast_runner()
    with anyio.fail_after(15):
        events = [evt async for evt in runner.run("hello", _CONTINUE)]
    assert not any(isinstance(e, TurnEvent) for e in events)
    assert isinstance(events[-1], CompletedEvent)
    await _assert_session_released(SID)


@pytest.mark.usefixtures("_fresh_registries")
async def test_816_cancelled_continue_run_releases_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/cancel of a /continue run mid-session (the bridge cancels the run's
    scope): the finally must still resolve the real session id."""
    _watchdog_settings(monkeypatch, post_result_limbo_grace=60)
    os.environ["FAKE_CLAUDE_SCENARIO"] = "followup"
    runner = _fast_runner()
    seen_alive: list[bool] = []
    with anyio.fail_after(15):
        with anyio.CancelScope() as scope:
            async for evt in runner.run("hello", _CONTINUE):
                if isinstance(evt, CompletedEvent):
                    seen_alive.append(claude_mod.is_session_alive(SID))
                    scope.cancel()
    assert seen_alive == [True]
    await _assert_session_released(SID)


async def test_816_cleanup_skips_session_owned_by_another_run() -> None:
    """Hardening: a late cleanup from an old run must not deregister a
    newer process that now owns the same session id."""
    sid = "owned-elsewhere"
    old_state = object()
    new_state = object()
    claude_mod._SESSION_BG_STATE[sid] = new_state  # type: ignore[assignment]
    claude_mod._SESSION_STDIN[sid] = object()  # type: ignore[assignment]
    try:
        with capture_logs() as logs:
            claude_mod._cleanup_session_registries(sid, owner_state=old_state)  # type: ignore[arg-type]
        assert claude_mod.is_session_alive(sid)
        assert claude_mod._SESSION_BG_STATE[sid] is new_state
        assert any(e["event"] == "claude_runner.session_cleanup_skipped" for e in logs)
        claude_mod._cleanup_session_registries(sid, owner_state=new_state)  # type: ignore[arg-type]
        assert not claude_mod.is_session_alive(sid)
        assert sid not in claude_mod._SESSION_BG_STATE
    finally:
        claude_mod._cleanup_session_registries(sid)


@pytest.mark.parametrize("hook", ["stream_end_events", "process_error_events"])
async def test_816_stream_end_and_error_cleanup_keep_a_newer_owner(hook: str) -> None:
    """#816 review: ``stream_end_events`` / ``process_error_events`` run for
    the finishing process and must pass its state as the owner — otherwise
    they deregister a newer process that now owns the same session id."""
    sid = "owned-by-newer"
    runner = ClaudeRunner(claude_cmd="claude")
    old_state = claude_mod.ClaudeStreamState()
    new_state = claude_mod.ClaudeStreamState()
    claude_mod._SESSION_BG_STATE[sid] = new_state
    claude_mod._SESSION_STDIN[sid] = object()  # type: ignore[assignment]
    token = ResumeToken(engine=ENGINE, value=sid)
    try:
        if hook == "stream_end_events":
            runner.stream_end_events(resume=None, found_session=token, state=old_state)
        else:
            runner.process_error_events(
                1, resume=None, found_session=token, state=old_state
            )
        assert claude_mod.is_session_alive(sid)
        assert claude_mod._SESSION_BG_STATE[sid] is new_state
        # The owner's own end still cleans up.
        runner.stream_end_events(resume=None, found_session=token, state=new_state)
        assert not claude_mod.is_session_alive(sid)
    finally:
        claude_mod._cleanup_session_registries(sid)


# ── #383: a plan approval must not outlive its turn ─────────────────────────


def _plan_runner(
    mode: str = "plan", cls: type[ClaudeRunner] = _LiveRunner
) -> ClaudeRunner:
    return cls(claude_cmd=str(FAKE_CLI), permission_mode=mode)


def _plan_env(tmp_path: Path, **extra: str) -> Path:
    log = tmp_path / "stdin.log"
    os.environ["FAKE_CLAUDE_START_MODE"] = "plan"
    os.environ["FAKE_CLAUDE_STDIN_LOG"] = str(log)
    os.environ.update(extra)
    return log


def _stdin_kinds(log: Path) -> list[str]:
    if not log.exists():
        return []
    return [line.split(" ", 1)[1] for line in log.read_text().splitlines()]


def _answers(events: list[Any]) -> list[str | None]:
    """Turn answers without #793's `📋 Plan (approved)` preamble."""
    return [
        (t.answer or "").rsplit("---\n\n", 1)[-1]
        for t in _turns(events)
        if t.phase == "completed"
    ]


async def _answer_plans(evt: Any, *, approve: bool = True) -> None:
    """Tap Approve (or Deny) on every ExitPlanMode approval that surfaces."""
    action = getattr(evt, "action", None)
    if action is None or getattr(evt, "phase", None) != "started":
        return
    detail = action.detail or {}
    request_id = detail.get("request_id")
    if request_id and "ExitPlanMode" in (action.title or ""):
        from untether.runners.claude import send_claude_control_response

        assert await send_claude_control_response(request_id, approve)


def _followup_after(n_completions: int, *, approve: bool = True) -> Any:
    """on_event: answer plans; after ``n_completions`` turn closes, inject one
    follow-up via the queue path (it writes at once: the session is idle)."""
    seen = {"done": 0}

    async def on_event(evt: Any, runner: ClaudeRunner) -> None:
        await _answer_plans(evt, approve=approve)
        if isinstance(evt, CompletedEvent) or (
            isinstance(evt, TurnEvent) and evt.phase == "completed"
        ):
            seen["done"] += 1
            if seen["done"] == n_completions:
                assert await claude_mod.inject_when_idle(
                    SID, "next", command_uuid=str(uuid.uuid4())
                )

    return on_event


def _rearm_logs(logs: list[dict[str, Any]], event: str = "rearm_sent") -> list[Any]:
    return [e for e in logs if e["event"] == f"claude.permission_mode.{event}"]


async def test_383_followup_after_approval_runs_in_plan(tmp_path: Path) -> None:
    log = _plan_env(tmp_path)
    with capture_logs() as logs:
        events = await _collect(
            "plan_approve_followup",
            until=2,
            on_event=_followup_after(1),
            runner=_plan_runner(),
        )
    completed = next(e for e in events if isinstance(e, CompletedEvent))
    assert completed.answer.endswith("PLANNED")  # (#793 re-shows the plan)
    assert _answers(events) == ["MODE: plan"]
    kinds = _stdin_kinds(log)
    rearm = kinds.index("control_request:set_permission_mode")
    assert rearm < len(kinds) - 1 - kinds[::-1].index("user")  # before the follow-up
    sent = _rearm_logs(logs)
    assert [e["reason"] for e in sent] == ["idle"]
    assert _rearm_logs(logs, "rearm_ack")
    assert SID not in claude_mod._PLAN_EXIT_APPROVED


async def test_383_wake_turn_after_approval_runs_in_plan(tmp_path: Path) -> None:
    _plan_env(tmp_path)

    async def on_event(evt: Any, runner: ClaudeRunner) -> None:
        await _answer_plans(evt)

    with capture_logs() as logs:
        events = await _collect(
            "plan_approve_bg_bash_wake",
            until=2,
            on_event=on_event,
            runner=_plan_runner(),
        )
    starts = [t for t in _turns(events) if t.phase == "started"]
    assert starts[0].reason == "task_finished"
    assert _answers(events) == ["MODE: plan"]
    assert [e["reason"] for e in _rearm_logs(logs)] == ["idle"]


class _LateRearmRunner(_LiveRunner):
    """The rejected placement (#383 §4 alt. 10): the idle re-arm only goes
    out with the post-yield drains, i.e. after the bridge's on_completed."""

    async def _drain_plan_rearm_pre_yield(
        self, state: Any, *, stdin: Any = None
    ) -> None:
        return None


@pytest.mark.parametrize(
    ("cls", "expected"),
    [(_LiveRunner, "MODE: plan"), (_LateRearmRunner, "MODE: default")],
)
async def test_383_queued_wake_beats_a_slow_consumer(
    tmp_path: Path, cls: type[ClaudeRunner], expected: str
) -> None:
    """The wake-turn race: the CLI starts a queued wake turn 50 ms after the
    result, reading no stdin line first, while the bridge sits in
    on_completed for 2 s. Only the pre-yield re-arm wins; the negative
    control proves the test detects the late placement."""
    log = _plan_env(tmp_path, FAKE_CLAUDE_WAKE_AFTER_RESULT_S="0.05")

    async def on_event(evt: Any, runner: ClaudeRunner) -> None:
        await _answer_plans(evt)
        if isinstance(evt, CompletedEvent):
            await anyio.sleep(2.0)  # the bridge's on_completed

    events = await _collect(
        "plan_approve_queued_wake",
        until=2,
        on_event=on_event,
        runner=_plan_runner(cls=cls),
    )
    assert _answers(events) == [expected]
    lines = log.read_text().splitlines()
    rearm_at = next(float(ln.split()[0]) for ln in lines if "set_permission_mode" in ln)
    wake_at = next(float(ln.split()[0]) for ln in lines if "turn_start:" in ln)
    assert (rearm_at < wake_at) is (expected == "MODE: plan")


async def test_383_errored_turn_still_rearms(tmp_path: Path) -> None:
    _plan_env(tmp_path)
    seen = {"done": 0}

    async def on_event(evt: Any, runner: ClaudeRunner) -> None:
        await _answer_plans(evt)
        if isinstance(evt, CompletedEvent) or (
            isinstance(evt, TurnEvent) and evt.phase == "completed"
        ):
            seen["done"] += 1
            if seen["done"] in (1, 2):
                assert await claude_mod.inject_when_idle(
                    SID, f"msg {seen['done']}", command_uuid=str(uuid.uuid4())
                )

    events = await _collect(
        "plan_approve_error_turn", until=3, on_event=on_event, runner=_plan_runner()
    )
    finals = [t for t in _turns(events) if t.phase == "completed"]
    assert finals[0].ok is False  # the approved turn errored
    assert finals[1].answer == "MODE: plan"


async def test_383_monitor_ticks_after_approval_run_in_plan(tmp_path: Path) -> None:
    _plan_env(tmp_path)

    async def on_event(evt: Any, runner: ClaudeRunner) -> None:
        await _answer_plans(evt)

    events = await _collect(
        "plan_approve_monitor_ticks",
        until=4,
        on_event=on_event,
        runner=_plan_runner(),
    )
    assert _answers(events) == [
        "TICK 1 MODE: plan",
        "TICK 2 MODE: plan",
        "TICK 3 MODE: plan",
    ]


async def test_383_plan_auto_monitor_ticks(tmp_path: Path) -> None:
    """Decision 6: plan-auto ticks are not re-armed (no gate to add, only
    cost); the user's follow-up is."""
    _plan_env(tmp_path)
    with capture_logs() as logs:
        events = await _collect(
            "plan_approve_monitor_ticks",
            until=5,
            on_event=_followup_after(4),
            runner=_plan_runner("plan-auto"),
        )
    assert _answers(events) == [
        "TICK 1 MODE: default",
        "TICK 2 MODE: default",
        "TICK 3 MODE: default",
        "MODE: plan",
    ]
    assert [e["reason"] for e in _rearm_logs(logs)] == ["followup"]


async def test_383_denied_plan_sends_no_rearm(tmp_path: Path) -> None:
    log = _plan_env(tmp_path)
    events = await _collect(
        "plan_deny_followup",
        until=2,
        on_event=_followup_after(1, approve=False),
        runner=_plan_runner(),
    )
    assert _answers(events) == ["MODE: plan"]
    assert "control_request:set_permission_mode" not in _stdin_kinds(log)


async def test_383_bypass_chat_sends_no_rearm(tmp_path: Path) -> None:
    log = tmp_path / "stdin.log"
    os.environ["FAKE_CLAUDE_STDIN_LOG"] = str(log)

    async def inject(evt: Any, runner: ClaudeRunner) -> None:
        if isinstance(evt, CompletedEvent):
            assert await claude_mod.inject_when_idle(
                SID, "second", command_uuid=str(uuid.uuid4())
            )

    await _collect("followup", until=2, on_event=inject)
    kinds = _stdin_kinds(log)
    assert kinds.count("user") == 2
    assert "control_request:set_permission_mode" not in kinds


async def test_383_no_status_frames_still_rearms(tmp_path: Path) -> None:
    _plan_env(tmp_path, FAKE_CLAUDE_NO_STATUS="1")
    with capture_logs() as logs:
        events = await _collect(
            "plan_approve_followup",
            until=2,
            on_event=_followup_after(1),
            runner=_plan_runner(),
        )
    assert _answers(events) == ["MODE: plan"]
    acks = _rearm_logs(logs, "rearm_ack")
    assert acks and acks[0]["mode"] == "plan"
    assert not [
        e
        for e in logs
        if e["event"] == "claude.permission_mode.changed" and e["source"] == "status"
    ]


async def test_383_rearm_error_closes_live_session_when_idle(tmp_path: Path) -> None:
    _plan_env(tmp_path, FAKE_CLAUDE_REARM_ERROR="1")
    runner = _plan_runner()
    runner._live_poll_s = 0.05

    async def on_event(evt: Any, runner: ClaudeRunner) -> None:
        await _answer_plans(evt)

    with capture_logs() as logs:
        events = await _collect(
            "plan_approve_followup", until=99, on_event=on_event, runner=runner
        )
    failed = _rearm_logs(logs, "rearm_failed")
    assert failed and failed[0]["log_level"] == "warning"
    closed = [e for e in logs if e["event"] == "claude.live_session.stdin_closed"]
    assert [e["reason"] for e in closed] == ["plan_rearm_failed"]
    completed = next(e for e in events if isinstance(e, CompletedEvent))
    assert completed.ok
    assert not [e for e in logs if e["event"] == "session.quarantined"]


class _NoRearmRunner(_LiveRunner):
    def new_state(self, prompt: str, resume: ResumeToken | None) -> Any:
        state = super().new_state(prompt, resume)
        state.rearm_plan_mode = False  # `[watchdog] rearm_plan_mode = false`
        return state


async def test_383_kill_switch(tmp_path: Path) -> None:
    log = _plan_env(tmp_path)
    events = await _collect(
        "plan_approve_followup",
        until=2,
        on_event=_followup_after(1),
        runner=_plan_runner(cls=_NoRearmRunner),
    )
    assert _answers(events) == ["MODE: default"]
    assert "control_request:set_permission_mode" not in _stdin_kinds(log)


# ── #383 C4: the approved plan's background agents defer the re-arm ────────


def _inject_at(*completions: int) -> Any:
    """on_event: answer plans; after each listed turn-close count, inject one
    follow-up via the queue path (the session is idle, so it writes at once)."""
    seen = {"done": 0}

    async def on_event(evt: Any, runner: ClaudeRunner) -> None:
        await _answer_plans(evt)
        if isinstance(evt, CompletedEvent) or (
            isinstance(evt, TurnEvent) and evt.phase == "completed"
        ):
            seen["done"] += 1
            if seen["done"] in completions:
                assert await claude_mod.inject_when_idle(
                    SID, f"msg {seen['done']}", command_uuid=str(uuid.uuid4())
                )

    return on_event


def _starts(events: list[Any]) -> list[TurnEvent]:
    return [t for t in _turns(events) if t.phase == "started"]


async def test_383_agent_wake_deferred_then_rearmed(tmp_path: Path) -> None:
    """P-3: a running subagent inherits the parent's mode, so the re-arm
    waits for the agent the approved turn launched. A follow-up meanwhile
    runs unplanned and says so; the agent's own wake turn and later
    follow-ups are planned again."""
    log = _plan_env(tmp_path, FAKE_CLAUDE_WAKE_S="1.5")
    with capture_logs() as logs:
        events = await _collect(
            "plan_approve_agent_wake",
            until=4,
            on_event=_inject_at(1, 3),
            runner=_plan_runner(),
        )
    assert _answers(events) == ["MODE: default", "MODE: plan", "MODE: plan"]
    starts = _starts(events)
    assert [t.reason for t in starts] == ["followup", "task_finished", "followup"]
    assert starts[0].detail["plan_deferred"] == {"agents": 1}
    assert not any("plan_deferred" in t.detail for t in starts[1:])
    kinds = _stdin_kinds(log)
    # The approved agent ran to the end unplanned; the re-arm followed its
    # end and beat the wake turn the CLI started by itself.
    assert "agent_end:a1:default" in kinds
    rearm = kinds.index("control_request:set_permission_mode")
    assert kinds.index("agent_end:a1:default") < rearm
    assert rearm < kinds.index("turn_start:plan")
    assert kinds.count("control_request:set_permission_mode") == 1
    deferred = _rearm_logs(logs, "rearm_deferred")
    assert deferred and deferred[0]["reason"] == "live_agents"
    assert deferred[0]["agents"] == 1
    assert [e["reason"] for e in _rearm_logs(logs)] == ["agents_done"]


async def test_383_deferral_does_not_chain(tmp_path: Path) -> None:
    """The unplanned follow-up launches a second agent; once the approved
    turn's agent ends, plan mode comes back although the second still runs."""
    log = _plan_env(tmp_path, FAKE_CLAUDE_WAKE_S="1.5")
    with capture_logs() as logs:
        events = await _collect(
            "plan_approve_agent_chain",
            until=4,
            on_event=_inject_at(1),
            runner=_plan_runner(),
        )
    assert _answers(events) == ["MODE: default", "MODE: plan", "MODE: plan"]
    kinds = _stdin_kinds(log)
    assert "agent_end:a1:default" in kinds
    assert "agent_end:a2:plan" in kinds  # a later turn's agent: not deferred for
    assert [e["reason"] for e in _rearm_logs(logs)] == ["agents_done"]


async def test_383_agent_before_approval_not_deferred(tmp_path: Path) -> None:
    """An agent launched in an earlier, planning turn ran under plan mode
    anyway: the approved turn's close re-arms at once."""
    _plan_env(tmp_path, FAKE_CLAUDE_WAKE_S="1.5")
    with capture_logs() as logs:
        events = await _collect(
            "plan_approve_agent_before",
            until=4,
            on_event=_inject_at(1, 2),
            runner=_plan_runner(),
        )
    assert _answers(events) == ["PLANNED", "MODE: plan", "MODE: plan"]
    assert not _rearm_logs(logs, "rearm_deferred")
    assert [e["reason"] for e in _rearm_logs(logs)] == ["idle"]


# ---------------------------------------------------------------------------
# #684: a withdrawn request in a follow-up turn
# ---------------------------------------------------------------------------


async def test_684_cancel_in_followup_turn_records_channel() -> None:
    """A follow-up turn is translated by the run's reader tasks, which inherit
    the run's chat (``get_run_channel_id`` ContextVar, set by the executor
    around ``handle_message``) — so a withdrawn request's record is scoped to
    the right chat and a late tap there reads "No longer needed"."""
    from untether.runners.claude import ControlRequestStatus, classify_control_request
    from untether.utils.paths import reset_run_channel_id, set_run_channel_id

    cmd = str(uuid.uuid4())

    async def inject(evt: Any, runner: ClaudeRunner) -> None:
        if isinstance(evt, CompletedEvent):
            assert await write_user_message(SID, "do it", command_uuid=cmd)

    runner = _LiveRunner(claude_cmd=str(FAKE_CLI), permission_mode="default")
    token = set_run_channel_id(68_400)
    try:
        with capture_logs() as logs:
            events = await _collect(
                "control_cancel_followup", until=2, on_event=inject, runner=runner
            )
    finally:
        reset_run_channel_id(token)

    start, end = [t for t in _turns(events) if t.phase in ("started", "completed")]
    assert end.answer == "Stopped."
    withdrawn = [
        e
        for e in events[events.index(start) : events.index(end)]
        if getattr(e, "phase", None) == "completed"
        and "withdrawn" in getattr(getattr(e, "action", None), "title", "")
    ]
    assert len(withdrawn) == 1
    record = claude_mod._HANDLED_REQUESTS["req-cancel-1"]
    assert record is not None
    assert (record.outcome, record.channel_id) == ("cancelled", 68_400)
    lookup = classify_control_request("req-cancel-1", channel_id=68_400)
    assert lookup.status is ControlRequestStatus.CANCELLED
    assert any(e["event"] == "control_request.cancelled_by_cli" for e in logs)


async def test_751_fake_cli_init_reports_different_mode() -> None:
    """`auto` requested, the CLI's first init reports `default` (as on
    Haiku): a warning row right after StartedEvent, the gate re-armed, and no
    re-check on the follow-up turn's init."""
    from untether.model import ActionEvent

    os.environ["FAKE_CLAUDE_INIT_PERMISSION_MODE"] = "default"
    runner = _LiveRunner(claude_cmd=str(FAKE_CLI), permission_mode="auto")
    cmd = str(uuid.uuid4())

    async def inject(evt: Any, _runner: ClaudeRunner) -> None:
        if isinstance(evt, CompletedEvent):
            assert await write_user_message(SID, "second", command_uuid=cmd)

    with capture_logs() as logs:
        events = await _collect("followup", until=2, on_event=inject, runner=runner)
    assert isinstance(events[0], StartedEvent)
    rows = [
        e
        for e in events
        if isinstance(e, ActionEvent)
        and e.action.id.startswith("claude.permission_mode_mismatch")
    ]
    assert [r.phase for r in rows] == ["started", "completed"]
    assert events.index(rows[0]) == 1
    assert rows[-1].action.title.endswith("approvals will be requested")
    assert any(isinstance(e, CompletedEvent) for e in events)
    assert _turns(events)[-1].answer == "ECHO: second"
    mismatch = [e for e in logs if e["event"] == "claude.permission_mode.mismatch"]
    assert len(mismatch) == 1
    assert mismatch[0]["prompting_rearmed"] is True


# ── #819: compaction over the fake ─────────────────────────────────────────


@pytest.fixture
def _fake_window():
    claude_mod._CONTEXT_WINDOWS["claude-haiku-fake"] = 200_000
    yield
    claude_mod._CONTEXT_WINDOWS.pop("claude-haiku-fake", None)


def _compaction_rows(events: list[Any]) -> list[Any]:
    from untether.model import ActionEvent

    return [
        e
        for e in events
        if isinstance(e, ActionEvent)
        and str(e.action.id).startswith("claude.compaction.")
    ]


def _pcts(events: list[Any]) -> list[Any]:
    from untether.model import ActionEvent

    return [
        e.action.detail["context_pct"]
        for e in events
        if isinstance(e, ActionEvent) and e.action.kind == "telemetry"
    ]


@pytest.mark.usefixtures("_fake_window")
async def test_819_auto_compact_mid_turn_single_turn() -> None:
    with capture_logs() as logs:
        events = await _collect("auto_compact_mid_turn", until=1)
    completed = [e for e in events if isinstance(e, CompletedEvent)]
    assert len(completed) == 1 and completed[0].answer == "done reading"
    assert _turns(events) == []  # compaction never opens a turn of its own
    rows = _compaction_rows(events)
    assert [r.phase for r in rows] == [
        "started",
        "updated",
        "updated",
        "completed",
        "completed",
    ]
    assert rows[-1].action.title == "🗜️ Context compacted · 170k → 30k tokens (auto)"
    assert _pcts(events) == [75, None, 20]
    assert completed[0].usage["compaction"]["trigger"] == "auto"
    assert completed[0].usage["compaction"]["manual_success"] is False
    assert any(e["event"] == "claude.compaction" for e in logs)
    # One StartedEvent resume (auto compaction sends no fresh init).
    assert len({e.resume.value for e in events if isinstance(e, StartedEvent)}) == 1


@pytest.mark.usefixtures("_fake_window")
async def test_819_live_compact_followup_is_its_own_turn() -> None:
    compact_cmd, next_cmd = str(uuid.uuid4()), str(uuid.uuid4())

    async def inject(evt: Any, runner: ClaudeRunner) -> None:
        if isinstance(evt, CompletedEvent):
            assert await write_user_message(SID, "/compact", command_uuid=compact_cmd)
        if isinstance(evt, TurnEvent) and evt.phase == "completed" and evt.turn == 2:
            assert await write_user_message(SID, "after", command_uuid=next_cmd)

    with capture_logs() as logs:
        events = await _collect("compact_followup", until=3, on_event=inject)
    turns = _turns(events)
    assert [(t.turn, t.phase) for t in turns] == [
        (2, "started"),
        (2, "completed"),
        (3, "started"),
        (3, "completed"),
    ]
    compact_start, compact_end = turns[0], turns[1]
    assert compact_start.reason == "followup"
    assert compact_start.command_uuid == compact_cmd
    between = events[events.index(compact_start) + 1 : events.index(compact_end)]
    rows = _compaction_rows(between)
    assert rows and rows[-1].action.title.endswith("(manual)")
    assert compact_end.ok is True and compact_end.answer == ""
    assert compact_end.usage["compaction"]["manual_success"] is True
    # % ctx: 30 % before, cleared by the boundary, 10 % after.
    assert _pcts(events) == [30, 30, None, 10]
    assert turns[3].answer == "ECHO: after"
    assert not any(
        e["event"] == "claude.live_session.closed_after_result" for e in logs
    )


# ── #928: the CLI's empty no-query results are not turns ───────────────────


def _nq(**overrides: Any) -> dict[str, Any]:
    """The CLI's documented no-query result (SDK docs; CLI 2.1.289)."""
    obj: dict[str, Any] = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "duration_ms": 2,
        "duration_api_ms": 0,
        "num_turns": 0,
        "result": "",
        "total_cost_usd": 0.01,
        "usage": {"input_tokens": 0, "output_tokens": 0},
        "origin": {"kind": "task-notification"},
    }
    obj.update(overrides)
    return {k: v for k, v in obj.items() if v is not _DROP}


_DROP = object()


def _first(state: Any, factory: Any) -> None:
    h._first_turn(state, factory)


def _feed(state: Any, factory: Any, *objs: dict[str, Any]) -> list[Any]:
    return h._feed(state, factory, *objs)


def _logs_named(logs: list[dict], name: str) -> list[dict]:
    return [e for e in logs if e["event"] == name]


def test_928_no_query_result_absorbed_when_no_turn_open() -> None:
    state, factory = h._state()
    _first(state, factory)
    turn_before = state.turn
    with capture_logs() as logs:
        events = _feed(state, factory, _nq())
    assert events == []
    assert state.turn == turn_before
    assert state.completed_turns == 1
    assert state.no_query_results == 1
    assert not state.turn_open
    (absorbed,) = _logs_named(logs, "claude.turn.no_query")
    assert absorbed["opened"] is False and absorbed["log_level"] == "info"
    assert absorbed["after_turn"] == turn_before
    assert absorbed["origin_kind"] == "task-notification"
    assert _logs_named(logs, "claude.turn.started") == []


def test_928_no_query_in_init_opened_turn_closes_as_no_query() -> None:
    state, factory = h._state()
    _first(state, factory)
    with capture_logs() as logs:
        events = _feed(state, factory, h._init(), _nq())
    turns = [(e.phase, e.reason) for e in events if isinstance(e, TurnEvent)]
    assert turns == [("started", "unknown"), ("completed", "no_query")]
    done = [e for e in events if isinstance(e, TurnEvent)][-1]
    assert done.ok is True and done.answer == "" and done.detail == {}
    assert not any(isinstance(e, CompletedEvent) for e in events)
    assert state.completed_turns == 1  # no #896 accounting wait armed
    assert state.unattributed_turn_completed_at is None
    assert state.no_query_results == 1
    (completed,) = _logs_named(logs, "claude.turn.completed")
    assert completed["reason"] == "no_query"
    assert completed["origin_kind"] == "task-notification"
    (nq,) = _logs_named(logs, "claude.turn.no_query")
    assert nq["opened"] is True and nq["turn"] == 2 and nq["opened_as"] == "unknown"


def test_928_absorb_does_not_spend_idle_attribution() -> None:
    state, factory = h._state()
    _first(state, factory)
    state.turn_notifications = ["bg a2"]
    state.turn_notification_ids = ["a2"]
    assert _feed(state, factory, _nq()) == []
    assert state.turn_notifications == ["bg a2"]
    events = _feed(state, factory, h._init())
    (opened,) = [e for e in events if isinstance(e, TurnEvent)]
    assert opened.reason == "task_finished"
    assert opened.detail["tasks"] == ["bg a2"]


def test_928_no_query_absorb_keeps_idle_rewake_candidate() -> None:
    state, factory = h._state()
    _first(state, factory)
    h._idle_rewake(state, factory)  # #923's idle candidate
    assert state.hook_idle_rewake_hint is not None
    assert _feed(state, factory, _nq()) == []
    with capture_logs() as logs:
        events = _feed(state, factory, h._init())
    (opened,) = [e for e in events if isinstance(e, TurnEvent)]
    assert opened.reason == "hook_rewake"
    (attributed,) = _logs_named(logs, "claude.turn.hook_rewake")
    assert attributed["attributed"] == "open_idle"


@pytest.mark.parametrize("strength", ["strong", "weak", "carried"])
def test_928_case_i_tail_opened_as_hook_rewake_is_no_query_and_restores_hint(
    strength: str,
) -> None:
    """Review amendment 1: an ``init``-opened no-query tail that took a hook
    hint must not render as an empty pushed 🪝 — it closes as ``no_query``
    and the hint goes back for the real rewake turn."""
    state, factory = h._state()
    if strength == "weak":
        _first(state, factory)
        h._idle_rewake(state, factory)
    else:
        h._first_turn(state, factory, "h-stop")
        h._feed(
            state,
            factory,
            h._response("h-stop", "Stop", outcome="error", exit_code=2),
        )
        if strength == "carried":
            # Past the 10 s open TTL, inside the 60 s carry TTL.
            name, event, _ts = state.hook_rewake_hint  # type: ignore[misc]
            state.hook_rewake_hint = (name, event, time.monotonic() - 30.0)
    events = _feed(state, factory, h._init(), _nq())
    turns = [(e.phase, e.reason) for e in events if isinstance(e, TurnEvent)]
    opened_as = "unknown" if strength == "carried" else "hook_rewake"
    assert turns == [("started", opened_as), ("completed", "no_query")]
    assert state.turn_hook_hint is None
    if strength == "weak":
        assert state.hook_idle_rewake_hint is not None
        assert state.hook_idle_rewake_hint[3] >= 101.0
    else:
        assert state.hook_rewake_hint is not None
    # The real rewake turn that follows still gets its label.
    events = _feed(
        state,
        factory,
        h._init(),
        h._text("finding"),
        h._result("finding", origin={"kind": "task-notification"}),
    )
    reasons = [(e.phase, e.reason) for e in events if isinstance(e, TurnEvent)]
    if strength == "carried":
        # Still stale at open: carried in, confirmed by ``origin``.
        assert reasons == [("started", "unknown"), ("completed", "hook_rewake")]
    else:
        assert reasons == [("started", "hook_rewake"), ("completed", "hook_rewake")]


def test_928_no_query_tail_does_not_pair_a_later_task_end() -> None:
    from untether.runners.claude import ClaudeTask, _note_task_end

    state, factory = h._state()
    _first(state, factory)
    _feed(state, factory, h._init(), _nq())  # case I tail
    task = ClaudeTask(task_id="a2", tool_use_id="toolu_a2", description="bg a2")
    task.is_backgrounded = True
    state.tasks["a2"] = task
    with capture_logs() as logs:
        _note_task_end(state, task)
    assert _logs_named(logs, "claude.turn.task_end_paired") == []
    assert "a2" not in state.announced_task_ids
    state.turn_notifications = ["bg a2"]
    state.turn_notification_ids = ["a2"]
    events = _feed(state, factory, h._init())
    (opened,) = [e for e in events if isinstance(e, TurnEvent)]
    assert opened.reason == "task_finished"
    assert "already_announced" not in opened.detail


@pytest.mark.parametrize(
    "overrides",
    [
        {"num_turns": 1},
        {"duration_api_ms": 900},
        {"result": "x"},
        {"is_error": True, "subtype": "error_during_execution"},
        {"origin": {"kind": "human"}},
        {"origin": _DROP},
        {"local_command": "compact"},
        {"terminal_reason": "aborted_tools"},
    ],
    ids=[
        "turns",
        "api_ms",
        "result",
        "error",
        "human",
        "no_origin",
        "local_command",
        "aborted",
    ],
)
def test_928_negatives_keep_todays_unknown_turn(overrides: dict[str, Any]) -> None:
    state, factory = h._state()
    _first(state, factory)
    events = _feed(state, factory, _nq(**overrides))
    turns = [(e.phase, e.reason) for e in events if isinstance(e, TurnEvent)]
    assert turns == [("started", "unknown"), ("completed", "unknown")]
    assert state.completed_turns == 2
    assert state.no_query_results == 0


def test_928_pending_followup_is_never_absorbed() -> None:
    state, factory = h._state()
    _first(state, factory)
    state.pending_command_uuid = "cmd-1"  # a ScheduleWakeup / follow-up
    events = _feed(state, factory, _nq())
    assert [e.reason for e in events if isinstance(e, TurnEvent)][-1] != "no_query"
    assert state.completed_turns == 2


def test_928_turn_with_assistant_text_is_not_no_query() -> None:
    state, factory = h._state()
    _first(state, factory)
    events = _feed(state, factory, h._init(), h._text("hi"), _nq())
    turns = [(e.phase, e.reason) for e in events if isinstance(e, TurnEvent)]
    assert turns == [("started", "unknown"), ("completed", "unknown")]


def test_928_no_query_on_task_finished_turn_is_unchanged() -> None:
    """Scope guard (§11): a ``task_finished`` turn is never reclassified."""
    state, factory = h._state()
    _first(state, factory)
    state.turn_notifications = ["bg a1"]
    state.turn_notification_ids = ["a1"]
    events = _feed(state, factory, h._init(), _nq())
    turns = [(e.phase, e.reason) for e in events if isinstance(e, TurnEvent)]
    assert turns == [("started", "task_finished"), ("completed", "task_finished")]


def test_928_stop_at_limit_not_held_by_no_query() -> None:
    from untether.runners.claude import LiveSession

    state, factory = h._state()
    _first(state, factory)
    live = LiveSession(session_id="nq", state=state, stdin=None)
    live.accounting_armed = True
    live.accounted_turns = state.completed_turns
    _feed(state, factory, h._init(), _nq())  # case I
    assert live.result_unaccounted is False
    _feed(state, factory, _nq())  # case R
    assert live.result_unaccounted is False


def test_928_is_no_query_result_predicate() -> None:
    from untether.runners.claude import _is_no_query_result
    from untether.schemas.claude import StreamResultMessage

    def msg(**kw: Any) -> StreamResultMessage:
        base: dict[str, Any] = {
            "subtype": "success",
            "duration_ms": 2,
            "duration_api_ms": 0,
            "is_error": False,
            "num_turns": 0,
            "session_id": "s",
            "result": "",
            "origin": {"kind": "task-notification"},
        }
        base.update(kw)
        return StreamResultMessage(**base)

    assert _is_no_query_result(msg()) is True
    assert _is_no_query_result(msg(result="  \n")) is True
    assert _is_no_query_result(msg(result=None)) is True
    assert _is_no_query_result(msg(structured_output={"a": 1})) is False
    assert _is_no_query_result(msg(local_command={"name": "compact"})) is False
    assert _is_no_query_result(msg(terminal_reason="aborted_streaming")) is False
    assert _is_no_query_result(msg(terminal_reason="completed")) is True
    assert _is_no_query_result(msg(origin="task-notification")) is False
    assert _is_no_query_result(msg(num_turns=2)) is False


async def test_928_agent_wake_tail_absorbed_case_r() -> None:
    with capture_logs() as logs:
        events = await _collect("agent_wake_no_query_tail", until=3)
    turns = _turns(events)
    assert [(t.phase, t.reason) for t in turns] == [
        ("started", "task_finished"),
        ("completed", "task_finished"),
        ("started", "task_finished"),
        ("completed", "task_finished"),
    ]
    assert "already_announced" not in turns[2].detail
    (nq,) = [e for e in logs if e["event"] == "claude.turn.no_query"]
    assert nq["opened"] is False
    assert not [e for e in logs if e["event"] == "claude.turn.task_end_paired"]


async def test_928_agent_wake_tail_case_i() -> None:
    os.environ["FAKE_CLAUDE_NO_QUERY_INIT"] = "1"
    with capture_logs() as logs:
        events = await _collect("agent_wake_no_query_tail", until=4)
    turns = _turns(events)
    assert [(t.phase, t.reason) for t in turns] == [
        ("started", "task_finished"),
        ("completed", "task_finished"),
        ("started", "unknown"),
        ("completed", "no_query"),
        ("started", "task_finished"),
        ("completed", "task_finished"),
    ]
    assert "already_announced" not in turns[4].detail
    (nq,) = [e for e in logs if e["event"] == "claude.turn.no_query"]
    assert nq["opened"] is True
    assert not [e for e in logs if e["event"] == "claude.turn.task_end_paired"]
