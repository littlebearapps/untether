"""#776 phase 01: native background-task map from Claude's ``system/task_*`` events.

Event shapes are verbatim from live probes on Claude Code 2.1.283 (see
``docs/findings/2026-09-27-claude-live-session-probes.md``), with uuid and
session_id normalised.
"""

from __future__ import annotations

import json
import time

import pytest
from structlog.testing import capture_logs

from untether.runners.claude import (
    BG_BASH_MAX_KEEP_S,
    ClaudeStreamState,
    _bash_output_activity,
    _live_background_counts,
    background_task_summary,
    has_live_background_work,
    latest_background_activity,
    latest_background_progress,
    translate_claude_event,
)
from untether.schemas import claude as claude_schema

SID = "sess-776"


def _feed(state: ClaudeStreamState, payload: dict) -> list:
    payload = {"session_id": SID, **payload}
    event = claude_schema.decode_stream_json_line(json.dumps(payload))
    return translate_claude_event(
        event, title="claude", state=state, factory=state.factory
    )


def _tool_use(name: str, tool_id: str, raw_input: dict) -> dict:
    return {
        "type": "assistant",
        "message": {
            "id": "msg_1",
            "role": "assistant",
            "model": "claude-haiku",
            "content": [
                {"type": "tool_use", "id": tool_id, "name": name, "input": raw_input}
            ],
        },
    }


def _text(message_id: str, text: str) -> dict:
    return {
        "type": "assistant",
        "message": {
            "id": message_id,
            "role": "assistant",
            "model": "claude-test",
            "content": [{"type": "text", "text": text}],
        },
    }


def _snapshot(*tasks: tuple[str, str, str]) -> dict:
    return {
        "type": "system",
        "subtype": "background_tasks_changed",
        "tasks": [
            {"task_id": tid, "task_type": ttype, "description": desc}
            for tid, ttype, desc in tasks
        ],
    }


def _started_bash(task_id: str, tool_use_id: str, desc: str = "sleep 20") -> dict:
    return {
        "type": "system",
        "subtype": "task_started",
        "task_id": task_id,
        "tool_use_id": tool_use_id,
        "description": desc,
        "is_backgrounded": True,
        "task_type": "local_bash",
    }


def _started_agent(task_id: str, tool_use_id: str) -> dict:
    return {
        "type": "system",
        "subtype": "task_started",
        "task_id": task_id,
        "tool_use_id": tool_use_id,
        "description": "Research the thing",
        "subagent_type": "general-purpose",
        "is_backgrounded": True,
        "spawn_depth": 1,
        "task_type": "local_agent",
        "prompt": "Go research the thing",
    }


def _updated(task_id: str, status: str) -> dict:
    return {
        "type": "system",
        "subtype": "task_updated",
        "task_id": task_id,
        "patch": {"status": status, "end_time": 1790500249636},
    }


def _notification(task_id: str, tool_use_id: str, status: str) -> dict:
    return {
        "type": "system",
        "subtype": "task_notification",
        "task_id": task_id,
        "tool_use_id": tool_use_id,
        "status": status,
        "output_file": "/tmp/x.output",
        "summary": "done",
    }


# ── schema ──────────────────────────────────────────────────────────────────


def test_task_event_fields_decode() -> None:
    event = claude_schema.decode_stream_json_line(
        json.dumps({"session_id": SID, **_started_agent("a1", "toolu_a")})
    )
    assert isinstance(event, claude_schema.StreamSystemMessage)
    assert event.task_id == "a1"
    assert event.task_type == "local_agent"
    assert event.is_backgrounded is True
    assert event.subagent_type == "general-purpose"
    assert event.spawn_depth == 1


def test_command_lifecycle_decodes() -> None:
    event = claude_schema.decode_stream_json_line(
        json.dumps(
            {
                "type": "command_lifecycle",
                "command_uuid": "11111111-1111-4111-8111-111111111111",
                "state": "queued",
                "uuid": "u",
                "session_id": SID,
            }
        )
    )
    assert isinstance(event, claude_schema.StreamCommandLifecycleMessage)
    assert event.command_uuid == "11111111-1111-4111-8111-111111111111"
    assert event.state == "queued"


def test_command_lifecycle_translates_to_nothing() -> None:
    state = ClaudeStreamState()
    assert (
        _feed(state, {"type": "command_lifecycle", "command_uuid": "x", "state": "x"})
        == []
    )


# ── liveness ────────────────────────────────────────────────────────────────


def test_task_started_bg_bash_is_live() -> None:
    state = ClaudeStreamState()
    assert _feed(state, _started_bash("b1", "toolu_b")) == []
    assert state.tasks["b1"].is_backgrounded is True
    assert has_live_background_work(state) is True
    assert state.background_observed is True


def test_task_started_bg_agent_is_live() -> None:
    state = ClaudeStreamState()
    _feed(state, _started_agent("a1", "toolu_a"))
    assert state.tasks["a1"].subagent_type == "general-purpose"
    assert has_live_background_work(state) is True


def test_subagent_owned_foreground_task_is_not_live() -> None:
    state = ClaudeStreamState()
    _feed(
        state,
        {
            "type": "system",
            "subtype": "task_started",
            "task_id": "f1",
            "owned_by_subagent": True,
            "is_backgrounded": False,
            "task_type": "local_bash",
            "description": "ls",
        },
    )
    assert has_live_background_work(state) is False


def _started_subagent_bg(task_id: str) -> dict:
    return {
        "type": "system",
        "subtype": "task_started",
        "task_id": task_id,
        "tool_use_id": "toolu_sub",
        "description": 'Wait 75 seconds then print "recheck"',
        "owned_by_subagent": True,
        "is_backgrounded": True,
        "task_type": "local_bash",
    }


def test_subagent_backgrounded_task_holds_the_session() -> None:
    """#801 follow-up: a subagent's own backgrounded task outlives the agent
    that started it — it counts as live background work until it ends."""
    state = ClaudeStreamState()
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _started_subagent_bg("bz1"))
    _feed(state, _snapshot())  # the agent ends; the parent's list is empty
    _feed(state, _updated("a1", "completed"))
    task = state.tasks["bz1"]
    assert task.holds_session is True
    assert task.is_live_background is False  # still not a top-level task
    assert has_live_background_work(state) is True
    assert background_task_summary(state) == "⏳ 1 bg task"
    _feed(state, _updated("bz1", "completed"))
    assert has_live_background_work(state) is False


def test_subagent_backgrounded_task_ends_on_its_notification() -> None:
    state = ClaudeStreamState()
    _feed(state, _started_subagent_bg("bz1"))
    assert has_live_background_work(state) is True
    _feed(state, _notification("bz1", "toolu_sub", "completed"))
    assert has_live_background_work(state) is False


@pytest.mark.parametrize("status", ["completed", "killed"])
def test_task_updated_terminal_ends_task(status: str) -> None:
    state = ClaudeStreamState()
    _feed(state, _started_bash("b1", "toolu_b"))
    _feed(state, _updated("b1", status))
    assert state.tasks["b1"].status == status
    assert has_live_background_work(state) is False


def test_task_notification_stopped_ends_task() -> None:
    state = ClaudeStreamState()
    _feed(state, _started_bash("b1", "toolu_b"))
    _feed(state, _notification("b1", "toolu_b", "stopped"))
    assert has_live_background_work(state) is False


def test_task_notification_for_unknown_task_is_harmless() -> None:
    """Path B (F11): on --resume the stopped notification for the previous
    process's task arrives before init, for a task this state never saw."""
    state = ClaudeStreamState()
    assert _feed(state, _notification("gone", "toolu_x", "stopped")) == []
    assert has_live_background_work(state) is False


def test_task_progress_records_usage() -> None:
    state = ClaudeStreamState()
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(
        state,
        {
            "type": "system",
            "subtype": "task_progress",
            "task_id": "a1",
            "tool_use_id": "toolu_a",
            "description": "Running step",
            "usage": {"total_tokens": 52470, "tool_uses": 2, "duration_ms": 4314},
            "last_tool_name": "Bash",
        },
    )
    task = state.tasks["a1"]
    assert task.last_usage == {
        "total_tokens": 52470,
        "tool_uses": 2,
        "duration_ms": 4314,
    }
    assert task.last_tool_name == "Bash"
    # #777: the progress description is the current step, not the label.
    assert task.last_step == "Running step"
    assert task.description == "Research the thing"


def test_background_tasks_changed_snapshot_reconciles_missing_task() -> None:
    state = ClaudeStreamState()
    _feed(state, _snapshot(("b1", "local_bash", "sleep")))
    _feed(state, _started_bash("b1", "toolu_b"))
    assert has_live_background_work(state) is True
    # Snapshot without b1 and no task_updated: the snapshot is authoritative.
    _feed(state, _snapshot())
    assert has_live_background_work(state) is False
    assert state.tasks["b1"].status == "ended"


def test_snapshot_before_task_started_registers_placeholder() -> None:
    """The CLI emits background_tasks_changed a moment before task_started."""
    state = ClaudeStreamState()
    _feed(state, _snapshot(("b1", "local_bash", "sleep 20")))
    assert has_live_background_work(state) is True
    _feed(state, _started_bash("b1", "toolu_b"))
    assert state.tasks["b1"].tool_use_id == "toolu_b"
    assert len(state.tasks) == 1


def test_monitor_registers_as_local_bash_and_ends_on_stream_end() -> None:
    """F10: Monitor is a local_bash background task; per-line ticks carry no
    task event; the stream end emits task_updated completed."""
    state = ClaudeStreamState()
    _feed(
        state,
        _tool_use("Monitor", "toolu_m", {"command": "tail -f x", "timeout_ms": 30000}),
    )
    _feed(state, _snapshot(("m1", "local_bash", "tick counter")))
    _feed(state, _started_bash("m1", "toolu_m", desc="tick counter"))
    assert has_live_background_work(state) is True
    assert background_task_summary(state) == "⏳ 1 watcher"
    _feed(state, _updated("m1", "completed"))
    assert has_live_background_work(state) is False
    assert background_task_summary(state) is None


# ── native vs legacy handles (D-4) ──────────────────────────────────────────


def test_native_events_make_legacy_bash_agent_handles_ignored() -> None:
    """Once the CLI speaks task events, the tool_use heuristics no longer
    decide liveness: a bg Agent whose native task completed is not live even
    though its legacy handle (900s bounded keep) would still say so."""
    state = ClaudeStreamState()
    _feed(state, _tool_use("Agent", "toolu_a", {"description": "x", "prompt": "y"}))
    assert "toolu_a" in state.live_bg_agents  # legacy handle registered
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _notification("a1", "toolu_a", "completed"))
    assert has_live_background_work(state) is False


def test_1172_nested_agent_without_flag_runs_foreground_and_never_holds() -> None:
    """#1172, probed on CLI 2.1.330: a subagent's own Agent call omits
    ``run_in_background`` and the CLI runs it in the foreground
    (``task_started.is_backgrounded: false``). The legacy handle still
    registers (``_agent_runs_in_background`` reads input only), but the parent's
    ``task_started`` always precedes the nested call, so the native map —
    which says foreground — already decides liveness and the #777 panel."""
    state = ClaudeStreamState()
    _feed(state, _tool_use("Agent", "toolu_p", {"description": "x", "prompt": "y"}))
    _feed(state, _started_agent("a_p", "toolu_p"))
    nested = _tool_use("Agent", "toolu_n", {"description": "n", "prompt": "PONG"})
    _feed(state, {**nested, "parent_tool_use_id": "toolu_p"})
    assert "toolu_n" in state.live_bg_agents  # legacy handle, inert here
    _feed(
        state,
        {**_started_agent("a_n", "toolu_n"), "is_backgrounded": False},
    )
    assert _live_background_counts(state) == (0, 1)  # the parent only
    _feed(state, _notification("a_n", "toolu_n", "completed"))
    _feed(state, _notification("a_p", "toolu_p", "completed"))
    assert has_live_background_work(state) is False


def test_legacy_fallback_when_no_task_events_seen() -> None:
    state = ClaudeStreamState()
    state.live_bg_bashes.add("toolu_X")
    state.bg_bash_deadlines["toolu_X"] = time.monotonic() + BG_BASH_MAX_KEEP_S
    assert state.native_tasks_seen is False
    assert has_live_background_work(state) is True


def test_schedule_wakeup_legacy_handle_still_counts_with_native_events() -> None:
    """F9: ScheduleWakeup emits no task events, so its handle stays live."""
    state = ClaudeStreamState()
    _feed(state, _started_bash("b1", "toolu_b"))
    _feed(state, _updated("b1", "completed"))
    state.live_wakeups["toolu_w"] = time.monotonic() + 90.0
    assert has_live_background_work(state) is True
    assert background_task_summary(state) == "⏳ 1 watcher"


def test_session_live_bg_count_counts_native_tasks() -> None:
    from untether.runners import claude as claude_mod

    state = ClaudeStreamState()
    _feed(state, _started_bash("b1", "toolu_b"))
    _feed(state, _started_agent("a1", "toolu_a"))
    claude_mod._SESSION_BG_STATE[SID] = state
    try:
        assert claude_mod.session_live_bg_count(SID) == 2
        _feed(state, _updated("b1", "completed"))
        assert claude_mod.session_live_bg_count(SID) == 1
    finally:
        claude_mod._SESSION_BG_STATE.pop(SID, None)


def test_background_task_summary_mixed() -> None:
    state = ClaudeStreamState()
    _feed(state, _started_bash("b1", "toolu_b"))
    _feed(state, _started_agent("a1", "toolu_a"))
    assert background_task_summary(state) == "⏳ 2 bg tasks"


# ── observability (#662) ────────────────────────────────────────────────────


def test_task_registered_and_ended_logs_emitted() -> None:
    state = ClaudeStreamState()
    with capture_logs() as logs:
        _feed(state, _started_agent("a1", "toolu_a"))
        _feed(state, _notification("a1", "toolu_a", "completed"))
    registered = [e for e in logs if e["event"] == "claude.task.registered"]
    ended = [e for e in logs if e["event"] == "claude.task.ended"]
    assert len(registered) == 1
    assert registered[0]["task_id"] == "a1"
    assert registered[0]["task_type"] == "local_agent"
    assert registered[0]["is_backgrounded"] is True
    assert registered[0]["log_level"] == "info"
    assert len(ended) == 1
    assert ended[0]["status"] == "completed"
    assert ended[0]["reason"] == "task_notification"


def _registered(logs: list) -> list:
    return [e for e in logs if e["event"] == "claude.task.registered"]


def test_1003_snapshot_then_task_started_registers_once() -> None:
    """#1003: the snapshot placeholder and the task_started that describes
    it are one task (same native ``task_id``) — one registration line."""
    state = ClaudeStreamState()
    with capture_logs() as logs:
        _feed(state, _snapshot(("a1", "local_agent", "Research the thing")))
        _feed(state, _started_agent("a1", "toolu_a"))
    registered = _registered(logs)
    assert len(registered) == 1
    assert registered[0]["task_id"] == "a1"
    assert registered[0]["source"] == "snapshot"
    # The upgrade from placeholder to described task is logged under its own
    # name, with what the snapshot entry could not say.
    confirmed = [e for e in logs if e["event"] == "claude.task.confirmed"]
    assert len(confirmed) == 1
    assert confirmed[0]["task_id"] == "a1"
    assert confirmed[0]["subagent_type"] == "general-purpose"
    assert confirmed[0]["tool_use_id"] == "toolu_a"
    assert len(state.tasks) == 1


def test_1003_task_started_then_snapshot_registers_once() -> None:
    state = ClaudeStreamState()
    with capture_logs() as logs:
        _feed(state, _started_agent("a1", "toolu_a"))
        _feed(state, _snapshot(("a1", "local_agent", "Research the thing")))
    registered = _registered(logs)
    assert len(registered) == 1
    assert registered[0]["source"] == "task_started"
    assert not [e for e in logs if e["event"] == "claude.task.confirmed"]


def test_1003_two_tasks_register_twice() -> None:
    state = ClaudeStreamState()
    with capture_logs() as logs:
        _feed(
            state,
            _snapshot(("a1", "local_agent", "Research"), ("b1", "local_bash", "sleep")),
        )
        _feed(state, _started_agent("a1", "toolu_a"))
        _feed(state, _started_bash("b1", "toolu_b"))
    assert sorted(e["task_id"] for e in _registered(logs)) == ["a1", "b1"]


def test_1003_resumed_task_logs_revived_not_registered_again() -> None:
    """A resumed agent reuses its task_id (#801): ``claude.task.revived``
    is its line, not a second registration."""
    state = ClaudeStreamState()
    with capture_logs() as logs:
        _feed(state, _started_agent("a1", "toolu_a"))
        _feed(state, _notification("a1", "toolu_a", "completed"))
        _feed(state, _started_agent("a1", "toolu_a2"))
    assert len(_registered(logs)) == 1
    assert sum(1 for e in logs if e["event"] == "claude.task.revived") == 1
    assert not [e for e in logs if e["event"] == "claude.task.confirmed"]


def test_task_ended_logged_once_for_updated_then_notification() -> None:
    state = ClaudeStreamState()
    with capture_logs() as logs:
        _feed(state, _started_bash("b1", "toolu_b"))
        _feed(state, _updated("b1", "completed"))
        _feed(state, _notification("b1", "toolu_b", "completed"))
    assert sum(1 for e in logs if e["event"] == "claude.task.ended") == 1


def test_foreground_subagent_task_logged_at_debug() -> None:
    state = ClaudeStreamState()
    with capture_logs() as logs:
        _feed(
            state,
            {
                "type": "system",
                "subtype": "task_started",
                "task_id": "f1",
                "owned_by_subagent": True,
                "is_backgrounded": False,
                "task_type": "local_bash",
            },
        )
    registered = [e for e in logs if e["event"] == "claude.task.registered"]
    assert registered[0]["log_level"] == "debug"


def test_verbatim_bg_bash_wake_sequence_flips_liveness_on_task_updated() -> None:
    """Exit gate: F1 sequence. Liveness follows task_updated, not the
    'running in background' tool_result."""
    state = ClaudeStreamState()
    _feed(
        state,
        _tool_use(
            "Bash", "toolu_b", {"command": "sleep 20", "run_in_background": True}
        ),
    )
    _feed(state, _snapshot(("b1", "local_bash", "sleep 20")))
    _feed(state, _started_bash("b1", "toolu_b"))
    _feed(
        state,
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_b",
                        "content": "Command running in background with ID: b1.",
                    }
                ],
            },
        },
    )
    assert has_live_background_work(state) is True  # still running
    _feed(state, _snapshot())
    _feed(state, _updated("b1", "completed"))
    _feed(state, _notification("b1", "toolu_b", "completed"))
    assert has_live_background_work(state) is False


# ── #801: a resumed (revived) background task ───────────────────────────────


def _result(answer: str = "ok") -> dict:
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


def _init() -> dict:
    return {"type": "system", "subtype": "init", "model": "claude-haiku"}


def test_task_started_for_ended_task_revives_it() -> None:
    """#801: Claude resuming a finished agent reuses its task_id and emits a
    fresh task_started — the task must be live again, not left terminal."""
    state = ClaudeStreamState()
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _snapshot())
    _feed(state, _updated("a1", "completed"))
    task = state.tasks["a1"]
    first_started = task.started_at
    assert has_live_background_work(state) is False
    with capture_logs() as logs:
        _feed(state, _started_agent("a1", "toolu_a"))
    assert task.status == "running"
    assert task.ended_at is None
    assert task.started_at >= first_started
    assert task.revived_count == 1
    assert has_live_background_work(state) is True
    revived = [e for e in logs if e["event"] == "claude.task.revived"]
    assert len(revived) == 1
    assert revived[0]["task_id"] == "a1"
    assert revived[0]["prior_status"] == "completed"
    assert revived[0]["source"] == "task_started"
    assert revived[0]["log_level"] == "info"
    # It ends again normally, with its own ended log.
    with capture_logs() as logs:
        _feed(state, _updated("a1", "completed"))
    assert has_live_background_work(state) is False
    assert sum(1 for e in logs if e["event"] == "claude.task.ended") == 1


def test_snapshot_relisting_ended_task_revives_it() -> None:
    """#801: the snapshot that precedes the resumed agent's task_started lists
    the id again; that alone revives it (the gap must not read as idle)."""
    state = ClaudeStreamState()
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _snapshot())
    _feed(state, _updated("a1", "completed"))
    ended_at = state.tasks["a1"].ended_at
    assert ended_at is not None
    state.tasks["a1"].ended_at = ended_at - 60.0  # ended a while ago
    _feed(state, _snapshot(("a1", "local_agent", "Research the thing")))
    assert state.tasks["a1"].status == "running"
    assert has_live_background_work(state) is True
    # The task_started that follows is not a second revival.
    _feed(state, _started_agent("a1", "toolu_a"))
    assert state.tasks["a1"].revived_count == 1
    assert has_live_background_work(state) is True


def test_snapshot_still_listing_a_just_ended_task_does_not_revive_it() -> None:
    """#801 guard: a snapshot straddling the end events (it still lists a task
    whose authoritative task_updated just ended it) must not pin the session."""
    state = ClaudeStreamState()
    _feed(state, _started_bash("b1", "toolu_b"))
    _feed(state, _updated("b1", "completed"))
    _feed(state, _snapshot(("b1", "local_bash", "sleep 20")))
    assert state.tasks["b1"].status == "completed"
    assert has_live_background_work(state) is False


def test_stale_snapshot_right_after_revival_does_not_re_end_it() -> None:
    """#801 race: task_started revives the task, then a snapshot computed
    before the revival (without the id) lands — the revival must stand; the
    authoritative task_updated still ends it."""
    state = ClaudeStreamState()
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _snapshot())
    _feed(state, _updated("a1", "completed"))
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _snapshot())
    assert has_live_background_work(state) is True
    # Once the revival is no longer fresh, the snapshot backstop applies again.
    state.tasks["a1"].started_at -= 60.0
    _feed(state, _snapshot())
    assert has_live_background_work(state) is False
    assert state.tasks["a1"].status == "ended"


def test_stale_snapshot_after_revival_then_task_updated_ends_it() -> None:
    state = ClaudeStreamState()
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _updated("a1", "completed"))
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _snapshot())
    _feed(state, _updated("a1", "completed"))
    assert has_live_background_work(state) is False


def test_task_updated_running_revives_ended_task() -> None:
    """#801: an explicit live status patch is as authoritative as task_started."""
    state = ClaudeStreamState()
    _feed(state, _started_bash("b1", "toolu_b"))
    _feed(state, _updated("b1", "completed"))
    _feed(state, _updated("b1", "running"))
    assert state.tasks["b1"].status == "running"
    assert state.tasks["b1"].revived_count == 1
    assert has_live_background_work(state) is True


def test_task_progress_does_not_revive_ended_task() -> None:
    """#801: task_progress carries no status — a straggler must not pin the
    session. The real resume path always sends task_started."""
    state = ClaudeStreamState()
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _notification("a1", "toolu_a", "completed"))
    _feed(
        state,
        {
            "type": "system",
            "subtype": "task_progress",
            "task_id": "a1",
            "usage": {"total_tokens": 1, "tool_uses": 1, "duration_ms": 1},
        },
    )
    assert state.tasks["a1"].status == "completed"
    assert has_live_background_work(state) is False


def test_revival_inside_unknown_wake_turn_keeps_next_end_announceable() -> None:
    """#801 x #785 (the nsd sequence): the wake turn opens ``unknown``, the
    agent ends inside it (retro-attributed at completion), Claude resumes the
    same agent in that turn — its NEXT finish is news, not a repeat."""
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _result("agent started"))
    assert state.completed_turns == 1
    # The wake turn opens before any task event names it.
    _feed(state, _init())
    assert state.turn_reason == "unknown"
    _feed(state, _snapshot())  # the agent ends inside the turn
    _feed(state, _updated("a1", "completed"))
    # ... and Claude sends it back to re-check (same task_id).
    _feed(state, _started_agent("a1", "toolu_a"))
    events = _feed(state, _result("sent it back, it's running now"))
    completed = [e for e in events if getattr(e, "phase", None) == "completed"]
    assert completed[0].detail.get("retro_attributed") is True
    assert "a1" not in state.announced_task_ids
    assert has_live_background_work(state) is True
    # The revived agent finishes while the parent idles.
    _feed(state, _snapshot())
    _feed(state, _updated("a1", "completed"))
    _feed(state, _notification("a1", "toolu_a", "completed"))
    events = _feed(state, _init())
    started = [e for e in events if getattr(e, "phase", None) == "started"]
    assert started[0].reason == "task_finished"
    assert not started[0].detail.get("already_announced")


def test_revival_clears_a_prior_announcement() -> None:
    """#801: a task whose first finish a wake turn delivered, then resumed in
    a later turn, has its next finish announced normally."""
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _result("agent started"))
    _feed(state, _snapshot())
    _feed(state, _updated("a1", "completed"))
    _feed(state, _notification("a1", "toolu_a", "completed"))
    _feed(state, _init())  # wake turn for the first finish
    assert state.turn_reason == "task_finished"
    assert "a1" in state.announced_task_ids
    _feed(state, _started_agent("a1", "toolu_a"))  # sent back in this turn
    assert "a1" not in state.announced_task_ids
    _feed(state, _result("running again"))
    _feed(state, _snapshot())
    _feed(state, _updated("a1", "completed"))
    _feed(state, _notification("a1", "toolu_a", "completed"))
    events = _feed(state, _init())
    started = [e for e in events if getattr(e, "phase", None) == "started"]
    assert started[0].reason == "task_finished"
    assert not started[0].detail.get("already_announced")


def test_795_task_records_the_turn_it_was_launched_in() -> None:
    state = ClaudeStreamState()
    _feed(state, _snapshot(("b1", "local_bash", "sleep 20")))
    _feed(state, _started_bash("b1", "toolu_b"))
    assert state.tasks["b1"].origin_turn == 1
    state.turn = 3
    _feed(state, _started_bash("b2", "toolu_c"))
    assert state.tasks["b2"].origin_turn == 3
    # Later events for the same task never move its origin.
    _feed(state, _started_bash("b1", "toolu_b"))
    assert state.tasks["b1"].origin_turn == 1


def test_795_revived_task_answers_the_turn_that_resumed_it() -> None:
    state = ClaudeStreamState()
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _updated("a1", "completed"))
    assert state.tasks["a1"].origin_turn == 1
    state.turn = 4
    _feed(state, _started_agent("a1", "toolu_a"))  # #801 revival
    assert state.tasks["a1"].origin_turn == 4


def test_777_subagent_task_is_linked_to_its_agent() -> None:
    state = ClaudeStreamState()
    _feed(state, _started_agent("a1", "toolu_a"))
    sub_tool = _tool_use("Bash", "toolu_sub", {"command": "sleep 75"})
    sub_tool["parent_tool_use_id"] = "toolu_a"
    _feed(state, sub_tool)
    _feed(
        state,
        {
            "type": "system",
            "subtype": "task_started",
            "task_id": "s1",
            "tool_use_id": "toolu_sub",
            "description": "sleep 75",
            "owned_by_subagent": True,
            "is_backgrounded": True,
            "task_type": "local_bash",
        },
    )
    assert state.tasks["s1"].owner_tool_use_id == "toolu_a"


def test_813_task_end_paired_records_announced_turn() -> None:
    """#813: two agents; an ``unknown`` ack turn completes, then one agent's
    end is paired with it — the task's own notification turn names THAT turn
    in ``announced_turns`` so the bridge files the ack under the right task."""
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _started_agent("a2", "toolu_b"))
    _feed(state, _result("two agents started"))
    # Wake turn 2 opens unnamed and completes before a1's end lands.
    _feed(state, _init())
    assert state.turn_reason == "unknown"
    _feed(state, _result("One of them is back."))
    ack_turn = state.turn
    with capture_logs() as logs:
        _feed(state, _updated("a1", "completed"))
    assert any(e["event"] == "claude.turn.task_end_paired" for e in logs)
    assert state.task_announced_turn["a1"] == ack_turn
    _feed(state, _notification("a1", "toolu_a", "completed"))
    events = _feed(state, _init())
    started = [e for e in events if getattr(e, "phase", None) == "started"]
    assert started[0].reason == "task_finished"
    assert started[0].detail["already_announced"] is True
    assert started[0].detail["announced_turns"] == [ack_turn]
    # A finish nothing paired carries no turn key.
    _feed(state, _result("a1 filed."))
    _feed(state, _updated("a2", "completed"))
    _feed(state, _notification("a2", "toolu_b", "completed"))
    events = _feed(state, _init())
    started = [e for e in events if getattr(e, "phase", None) == "started"]
    assert started[0].reason == "task_finished"
    assert "announced_turns" not in started[0].detail


# ── #829: background activity (the live-session hold's clock) ──────────────


def _progress(task_id: str, n: int = 1) -> dict:
    return {
        "type": "system",
        "subtype": "task_progress",
        "task_id": task_id,
        "tool_use_id": "toolu_a",
        "description": f"Running step {n}",
        "usage": {"total_tokens": 1000 + n, "tool_uses": n, "duration_ms": n},
        "last_tool_name": "Read",
    }


def _owned_foreground(task_id: str, tool_use_id: str) -> dict:
    return {
        "type": "system",
        "subtype": "task_started",
        "task_id": task_id,
        "tool_use_id": tool_use_id,
        "description": "make test",
        "owned_by_subagent": True,
        "is_backgrounded": False,
        "task_type": "local_bash",
    }


def _agent_with_sub_tool(state: ClaudeStreamState) -> None:
    _feed(state, _started_agent("a1", "toolu_a"))
    sub_tool = _tool_use("Bash", "toolu_long", {"command": "make test"})
    sub_tool["parent_tool_use_id"] = "toolu_a"
    _feed(state, sub_tool)


def test_829_start_and_progress_stamp_activity() -> None:
    state = ClaudeStreamState()
    before = time.monotonic()
    _feed(state, _started_agent("a1", "toolu_a"))
    task = state.tasks["a1"]
    assert task.last_progress_at >= before
    assert task.last_progress_source == "task_started"
    task.last_progress_at = 0.0
    _feed(state, _progress("a1"))
    assert task.last_progress_at >= before
    assert task.last_progress_source == "task_progress"


def test_829_revival_stamps_activity() -> None:
    state = ClaudeStreamState()
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _notification("a1", "toolu_a", "completed"))
    state.tasks["a1"].last_progress_at = 0.0
    _feed(state, _started_agent("a1", "toolu_a"))
    assert state.tasks["a1"].revived_count == 1
    assert state.tasks["a1"].last_progress_at > 0.0


def test_892_revived_task_counts_every_leg_but_not_the_idle_gap() -> None:
    """#892: a continued agent's elapsed time is its total active time — the
    first leg (~10 min) plus the second (50 s), not the idle gap between them
    and not just the last leg (the mac ``P4 · 50s · 267k tok`` row)."""
    from untether.background_status import format_done_row, task_elapsed

    state = ClaudeStreamState()
    _feed(state, _started_agent("a1", "toolu_a"))
    task = state.tasks["a1"]
    task.started_at -= 600.0  # first leg: 10 min
    _feed(state, _updated("a1", "completed"))
    assert task.ended_at is not None
    task.started_at -= 120.0  # …then idle for 2 min before the resume
    task.ended_at -= 120.0
    _feed(state, _started_agent("a1", "toolu_a"))  # SendMessage resumes it
    assert task.revived_count == 1
    task.started_at -= 50.0  # second leg: 50 s
    now = time.monotonic()
    assert 649.0 <= task_elapsed(task, now) < 652.0  # live row: both legs
    _feed(state, _updated("a1", "completed"))
    now = time.monotonic()
    assert 649.0 <= task_elapsed(task, now) < 651.0
    assert format_done_row(task, now) == "✅ Research the thing · 10m50s"
    # The current leg's own bounds are unchanged (bash timeouts, #801 grace).
    assert task.ended_at - task.started_at < 52.0


def test_892_continued_task_finish_is_labelled_continued() -> None:
    """#892: the re-announced finish of a revived agent says it continued,
    so the second ``🔔 Background task finished`` doesn't read as a repeat —
    via its notification (idle parent) and via retro-attribution (it ended
    inside an ``unknown`` wake turn). Its first finish is unmarked."""
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _result("agent started"))
    _feed(state, _snapshot())
    _feed(state, _updated("a1", "completed"))
    _feed(state, _notification("a1", "toolu_a", "completed"))
    events = _feed(state, _init())  # wake turn for the first finish
    started = [e for e in events if getattr(e, "phase", None) == "started"]
    assert started[0].detail["tasks"] == ["Research the thing"]
    _feed(state, _started_agent("a1", "toolu_a"))  # sent back in this turn
    _feed(state, _result("running again"))
    _feed(state, _snapshot())
    _feed(state, _updated("a1", "completed"))
    _feed(state, _notification("a1", "toolu_a", "completed"))
    events = _feed(state, _init())
    started = [e for e in events if getattr(e, "phase", None) == "started"]
    assert started[0].reason == "task_finished"
    assert started[0].detail["tasks"] == ["Research the thing (continued)"]
    # Resumed again; this time it ends inside a turn that opened unnamed.
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _result("once more"))
    _feed(state, _init())
    assert state.turn_reason == "unknown"
    _feed(state, _snapshot())
    _feed(state, _updated("a1", "completed"))
    events = _feed(state, _result("it's back"))
    completed = [e for e in events if getattr(e, "phase", None) == "completed"]
    assert completed[0].detail.get("retro_attributed") is True
    assert completed[0].detail["tasks"] == ["Research the thing (continued)"]


def test_829_progress_for_an_ended_task_is_not_activity() -> None:
    """A straggler frame for an ended id: no stamp, no re-arm, no revival."""
    state = ClaudeStreamState()
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _notification("a1", "toolu_a", "completed"))
    state.tasks["a1"].last_progress_at = 0.0
    _feed(state, _progress("a1"))
    assert state.tasks["a1"].last_progress_at == 0.0
    assert state.tasks["a1"].ended_at is not None
    assert latest_background_progress(state) is None


def test_829_owned_foreground_tool_start_and_end_stamp_the_owner() -> None:
    state = ClaudeStreamState()
    _agent_with_sub_tool(state)
    agent = state.tasks["a1"]
    agent.last_progress_at = 0.0
    _feed(state, _owned_foreground("bfg1", "toolu_long"))
    assert state.tasks["bfg1"].owner_tool_use_id == "toolu_a"
    assert agent.last_progress_at > 0.0
    assert agent.last_progress_source == "agent_tool"
    agent.last_progress_at = 0.0
    _feed(state, _notification("bfg1", "toolu_long", "completed"))
    assert agent.last_progress_at > 0.0


def test_829_agent_in_a_live_foreground_tool_counts_as_active_now() -> None:
    state = ClaudeStreamState()
    _agent_with_sub_tool(state)
    _feed(state, _owned_foreground("bfg1", "toolu_long"))
    state.tasks["a1"].last_progress_at = 0.0
    before = time.monotonic()
    activity = latest_background_activity(state)
    assert activity is not None
    assert activity.source == "agent_tool" and activity.task_id == "a1"
    assert activity.at >= before
    _feed(state, _notification("bfg1", "toolu_long", "completed"))
    state.tasks["a1"].last_progress_at = 5.0
    assert latest_background_progress(state) == 5.0  # the tool is over


def test_829_latest_progress_ignores_tasks_that_do_not_hold() -> None:
    state = ClaudeStreamState()
    _feed(state, _owned_foreground("f1", "toolu_x"))  # never holds
    assert latest_background_progress(state) is None
    _feed(state, _started_bash("b1", "toolu_b"))
    _feed(state, _started_agent("a1", "toolu_a"))
    state.tasks["b1"].last_progress_at = 10.0
    state.tasks["a1"].last_progress_at = 20.0
    state.tasks["f1"].last_progress_at = 99.0
    assert latest_background_progress(state) == 20.0
    # #383 C4's use: restricted to the exit-turn tasks.
    assert latest_background_progress(state, ["b1"]) == 10.0
    assert latest_background_progress(state, ["gone"]) is None
    _feed(state, _notification("a1", "toolu_a", "completed"))
    assert latest_background_progress(state) == 10.0


def test_829_bash_output_file_is_noted_from_the_tool_result() -> None:
    state = ClaudeStreamState()
    _feed(state, _started_bash("b1", "toolu_b"))
    _feed(
        state,
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_b",
                        "content": (
                            "Command running in background with ID: b1. Output is "
                            "being written to: /tmp/claude-1000/-x/s1/tasks/b1.output. "
                            "You will be notified when it completes."
                        ),
                    }
                ],
            },
        },
    )
    assert state.bg_output_files == {
        "toolu_b": "/tmp/claude-1000/-x/s1/tasks/b1.output"
    }


@pytest.mark.anyio
async def test_829_bash_output_activity_reads_mtime_and_skips_monitors(
    tmp_path,
) -> None:
    import os

    state = ClaudeStreamState()
    _feed(state, _started_bash("b1", "toolu_b"))
    _feed(state, _tool_use("Monitor", "toolu_m", {"command": "tail -f x"}))
    _feed(state, _started_bash("m1", "toolu_m", desc="monitor"))
    out_b = tmp_path / "b1.output"
    out_m = tmp_path / "m1.output"
    for path in (out_b, out_m):
        path.write_text("tick\n")
    state.bg_output_files = {"toolu_b": str(out_b), "toolu_m": str(out_m)}
    old = time.time() - 100
    os.utime(out_b, (old, old))
    activity = await _bash_output_activity(state)
    assert activity is not None and activity.task_id == "b1"
    assert activity.source == "bash_output"
    assert 95 <= time.monotonic() - activity.at <= 105
    # A Monitor's growing output never counts; a missing file is no activity.
    out_b.unlink()
    assert await _bash_output_activity(state) is None


@pytest.mark.anyio
async def test_959_unchanged_output_file_maps_to_the_same_activity_time(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#959: the hold re-arms when ``output.at > hold_started``. Re-deriving
    the monotonic time of an unchanged write from fresh wall/monotonic
    samples drifts by the sampling gap, so the same write could re-arm the
    hold again on every poll after the command stopped printing."""
    import os

    from untether.runners import claude as claude_mod

    state = ClaudeStreamState()
    _feed(state, _started_bash("b1", "toolu_b"))
    out = tmp_path / "b1.output"
    out.write_text("tick\n")
    state.bg_output_files = {"toolu_b": str(out)}
    stamp = time.time() - 1
    os.utime(out, (stamp, stamp))
    first = await _bash_output_activity(state)
    # The monotonic clock runs ahead of the wall clock between the samples
    # (a thread switch between them, or NTP slew).
    real_monotonic = time.monotonic
    monkeypatch.setattr(claude_mod.time, "monotonic", lambda: real_monotonic() + 0.01)
    second = await _bash_output_activity(state)
    assert first is not None and second is not None
    assert second.at == first.at
    # A new write is newer activity.
    os.utime(out, (stamp + 0.5, stamp + 0.5))
    third = await _bash_output_activity(state)
    assert third is not None and third.at > first.at


# ── #872: declared waits (background Bash timeout, pending wake-up) ─────────


def test_872_background_bash_timeout_is_recorded() -> None:
    state = ClaudeStreamState()
    _feed(
        state,
        _tool_use(
            "Bash",
            "toolu_x",
            {"command": "sleep 7000", "run_in_background": True, "timeout": 7200000},
        ),
    )
    assert state.bg_bash_timeouts == {"toolu_x": 7200.0}


@pytest.mark.parametrize(
    "raw_input",
    [
        {"command": "make", "timeout": 600000},  # foreground: not a budget
        {"command": "x", "run_in_background": True, "timeout": True},
        {"command": "x", "run_in_background": True, "timeout": "600000"},
        {"command": "x", "run_in_background": True, "timeout": 0},
        {"command": "x", "run_in_background": True, "timeout": -5},
        {"command": "x", "run_in_background": True, "timeout": None},
        {"command": "x", "run_in_background": True},
    ],
)
def test_872_foreground_or_invalid_timeouts_are_ignored(raw_input: dict) -> None:
    state = ClaudeStreamState()
    _feed(state, _tool_use("Bash", "toolu_x", raw_input))
    assert state.bg_bash_timeouts == {}


def test_872_declared_wait_until_bash() -> None:
    from untether.runners.claude import declared_wait_until

    state = ClaudeStreamState()
    _feed(state, _started_bash("b1", "toolu_b"))
    state.bg_bash_timeouts["toolu_b"] = 10.0
    t0 = state.tasks["b1"].started_at
    wait = declared_wait_until(state, grace_s=1.0, now=t0 + 2)
    assert wait is not None
    assert wait.until == pytest.approx(t0 + 11)
    assert wait.source == "bash_timeout" and wait.task_id == "b1"
    assert wait.declared_s == 10.0 and wait.remaining_s == pytest.approx(9.0)
    assert declared_wait_until(state, grace_s=1.0, now=t0 + 11.5) is None
    _feed(state, _updated("b1", "completed"))
    assert declared_wait_until(state, grace_s=1.0, now=t0 + 2) is None


def test_872_declared_wait_ignores_monitors_and_includes_subagent_bash() -> None:
    from untether.runners.claude import declared_wait_until

    state = ClaudeStreamState()
    _feed(state, _tool_use("Monitor", "toolu_m", {"command": "tail -f x"}))
    _feed(state, _started_bash("m1", "toolu_m", desc="monitor"))
    state.bg_bash_timeouts["toolu_m"] = 600.0
    now = time.monotonic()
    assert declared_wait_until(state, grace_s=0, now=now) is None
    # #801: a subagent's own backgrounded Bash holds the session — its
    # declared budget counts too.
    _feed(state, _started_subagent_bg("bz1"))
    state.bg_bash_timeouts["toolu_sub"] = 300.0
    wait = declared_wait_until(state, grace_s=0, now=now)
    assert wait is not None and wait.task_id == "bz1"


def test_872_declared_wait_until_wakeup() -> None:
    from untether.runners.claude import declared_wait_until

    state = ClaudeStreamState()
    now = time.monotonic()
    state.pending_wakeup_until = now + 90
    state.pending_wakeup_delay_s = 30.0
    wait = declared_wait_until(state, grace_s=0, now=now)
    assert wait is not None and wait.source == "scheduled_wakeup"
    assert wait.task_id is None and wait.declared_s == 30.0
    state.pending_wakeup_until = now - 1
    assert declared_wait_until(state, grace_s=0, now=now) is None
    # Bash 30 s and wake-up 90 s together: the later one wins.
    state.pending_wakeup_until = time.monotonic() + 90
    _feed(state, _started_bash("b1", "toolu_b"))
    state.bg_bash_timeouts["toolu_b"] = 30.0
    wait = declared_wait_until(state, grace_s=0)
    assert wait is not None and wait.source == "scheduled_wakeup"


# ── #825: late task ends during a wake turn ─────────────────────────────────


def _live_two_bash(state: ClaudeStreamState) -> None:
    state.live_mode = True
    _feed(state, _started_bash("b1", "toolu_b1", desc="job A"))
    _feed(state, _started_bash("b2", "toolu_b2", desc="job B"))
    _feed(state, _result("two jobs running"))
    assert state.completed_turns == 1


def test_825_late_end_in_task_finished_turn_is_collected() -> None:
    state = ClaudeStreamState()
    _live_two_bash(state)
    _feed(state, _updated("b1", "completed"))
    _feed(state, _notification("b1", "toolu_b1", "completed"))
    _feed(state, _init())
    assert state.turn_reason == "task_finished"
    # The opening task re-reporting its end mid-turn is never "late".
    _feed(state, _notification("b1", "toolu_b1", "completed"))
    _feed(state, _updated("b2", "completed"))
    assert state.turn_ended_tasks == [("b2", "job B")]
    # The model's next request (it sees B's notification) — R17-821.
    _feed(state, _text("msg_after_b2", "both done"))
    events = _feed(state, _result("both done"))
    completed = [e for e in events if getattr(e, "phase", None) == "completed"]
    assert completed[0].detail["tasks"] == ["job A", "job B"]
    assert completed[0].detail["late_tasks"] == ["job B"]
    assert "b2" in state.announced_task_ids


def test_825_late_end_after_last_request_is_deferred_not_named() -> None:
    """R17-821: B ends after the turn's last model request began — the model
    never saw it, so A's turn keeps its own header and B waits for its own
    wake turn (not announced)."""
    state = ClaudeStreamState()
    _live_two_bash(state)
    _feed(state, _updated("b1", "completed"))
    _feed(state, _notification("b1", "toolu_b1", "completed"))
    _feed(state, _init())
    _feed(state, _text("msg_final", "A done;"))
    _feed(state, _updated("b2", "completed"))
    _feed(state, _text("msg_final", " B is still running"))  # same request
    events = _feed(state, _result("A done; B is still running"))
    completed = [e for e in events if getattr(e, "phase", None) == "completed"]
    assert completed[0].detail["tasks"] == ["job A"]
    assert "late_tasks" not in completed[0].detail
    assert "b2" not in state.announced_task_ids
    assert [t[:2] for t in state.pending_late_tasks] == [("b2", "job B")]
    # Same message id streamed in more blocks is the same request.
    assert state.turn_model_requests == 1


def _tool_result(tool_id: str) -> dict:
    return {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": tool_id, "content": "ok"}
            ],
        },
    }


def _wake_turn_with_check(state: ClaudeStreamState, *, b_ends: str) -> list:
    """A's wake turn: the model runs one check (a tool call), the CLI sends
    the next request with its result, and the final message streams back.
    ``b_ends`` = when job B ends: ``"before_result"`` or ``"mid_generation"``
    (after that request was sent, before its first block arrived)."""
    _live_two_bash(state)
    _feed(state, _updated("b1", "completed"))
    _feed(state, _notification("b1", "toolu_b1", "completed"))
    _feed(state, _init())
    _feed(state, _tool_use("Bash", "toolu_check", {"command": "ps"}))
    if b_ends == "before_result":
        _feed(state, _updated("b2", "completed"))
    _feed(state, _tool_result("toolu_check"))
    if b_ends == "mid_generation":
        _feed(state, _updated("b2", "completed"))
    _feed(state, _text("msg_final", "A done; B ..."))
    return _feed(state, _result("A done; B ..."))


def test_825_late_end_during_slow_first_block_is_deferred() -> None:
    """R17RT (live re-test): B ended while the turn's last request was still
    thinking — after the tool result that sent it, ~19 s before its first
    block arrived. The model never saw B, so it is deferred, not named."""
    state = ClaudeStreamState()
    events = _wake_turn_with_check(state, b_ends="mid_generation")
    completed = [e for e in events if getattr(e, "phase", None) == "completed"]
    assert completed[0].detail["tasks"] == ["job A"]
    assert "late_tasks" not in completed[0].detail
    assert [t[:2] for t in state.pending_late_tasks] == [("b2", "job B")]
    # The request sent with the tool result isn't counted again on arrival.
    assert state.turn_model_requests == 2


def test_825_late_end_before_tool_result_is_seen() -> None:
    """B ended before the tool result that sent the next request: its
    notification went with that request, so the turn names B."""
    state = ClaudeStreamState()
    events = _wake_turn_with_check(state, b_ends="before_result")
    completed = [e for e in events if getattr(e, "phase", None) == "completed"]
    assert completed[0].detail["tasks"] == ["job A", "job B"]
    assert completed[0].detail["late_tasks"] == ["job B"]
    assert state.pending_late_tasks == []


def test_825_late_end_in_followup_turn_is_not_attributed() -> None:
    """A follow-up turn is the user's own reply — a task ending during it
    leaves its detail alone (negative)."""
    state = ClaudeStreamState()
    _live_two_bash(state)
    state.injected_commands["cmd-1"] = time.monotonic()
    state.pending_command_uuid = "cmd-1"
    _feed(state, _init())
    assert state.turn_reason == "followup"
    _feed(state, _updated("b2", "completed"))
    assert state.turn_ended_tasks == []
    events = _feed(state, _result("answered"))
    completed = [e for e in events if getattr(e, "phase", None) == "completed"]
    assert completed[0].reason == "followup"
    assert "tasks" not in completed[0].detail
    assert "late_tasks" not in completed[0].detail


# ── #825/#876: foreground → background transitions ──────────────────────────


def _started_fg_bash(task_id: str, tool_use_id: str, *, owned: bool = False) -> dict:
    payload = {
        **_started_bash(task_id, tool_use_id, desc="copy attempt"),
        "is_backgrounded": False,
    }
    if owned:
        payload["owned_by_subagent"] = True
    return payload


def _bg_patch(task_id: str, value: bool = True) -> dict:
    return {
        "type": "system",
        "subtype": "task_updated",
        "task_id": task_id,
        "patch": {"is_backgrounded": value},
    }


def test_task_updated_is_backgrounded_patch_promotes_foreground_task() -> None:
    state = ClaudeStreamState()
    _feed(state, _started_fg_bash("f1", "toolu_f"))
    assert has_live_background_work(state) is False
    with capture_logs() as logs:
        _feed(state, _bg_patch("f1"))
    task = state.tasks["f1"]
    assert task.is_backgrounded is True and task.status == "running"
    assert has_live_background_work(state) is True
    assert state.background_observed is True
    (moved,) = [e for e in logs if e["event"] == "claude.task.backgrounded"]
    assert moved["source"] == "task_updated" and moved["log_level"] == "info"


def test_snapshot_listing_promotes_known_parent_foreground_task() -> None:
    state = ClaudeStreamState()
    _feed(state, _started_fg_bash("f1", "toolu_f"))
    with capture_logs() as logs:
        _feed(state, _snapshot(("f1", "local_bash", "copy attempt")))
    assert state.tasks["f1"].is_backgrounded is True
    assert has_live_background_work(state) is True
    (moved,) = [e for e in logs if e["event"] == "claude.task.backgrounded"]
    assert moved["source"] == "snapshot"


def test_snapshot_never_promotes_subagent_owned_task() -> None:
    state = ClaudeStreamState()
    _feed(state, _started_fg_bash("s1", "toolu_s", owned=True))
    _feed(state, _snapshot(("s1", "local_bash", "copy attempt")))
    assert state.tasks["s1"].is_backgrounded is False
    assert has_live_background_work(state) is False


def test_is_backgrounded_patch_ignored_for_unknown_task_id() -> None:
    state = ClaudeStreamState()
    with capture_logs() as logs:
        _feed(state, _bg_patch("nope"))
    assert state.tasks == {}
    assert not any(e["event"] == "claude.task.backgrounded" for e in logs)


def test_promoted_subagent_task_holds_but_never_labels_a_wake_turn() -> None:
    """#825 review: the patch also promotes a subagent's moved command — it
    then holds the session (#801) but its finish is not the parent's news."""
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(state, _started_fg_bash("s1", "toolu_s", owned=True))
    _feed(state, _bg_patch("s1"))
    assert state.tasks["s1"].holds_session is True
    assert has_live_background_work(state) is True
    _feed(state, _result("working"))
    _feed(state, _updated("s1", "completed"))
    with capture_logs() as logs:
        _feed(state, _notification("s1", "toolu_s", "completed"))
    assert state.turn_notifications == []
    assert any(e["event"] == "claude.turn.notification_ignored" for e in logs)
    events = _feed(state, _init())
    started = [e for e in events if getattr(e, "phase", None) == "started"]
    assert started[0].reason == "unknown"


# ── #821: background agents active since the previous result ────────────────


def test_background_usage_counts_agents_active_since_previous_result() -> None:
    from untether.runners.claude import _background_usage

    state = ClaudeStreamState()
    _feed(state, _started_agent("a_old", "toolu_old"))
    _feed(state, _updated("a_old", "completed"))
    _feed(state, _started_agent("a_live", "toolu_live"))
    _feed(state, _started_bash("b1", "toolu_b"))
    now = time.monotonic()
    state.tasks["a_old"].ended_at = now - 50
    state.tasks["a_old"].last_progress_at = now - 60
    state.prev_result_at = now - 10
    usage = _background_usage(state, now)
    assert usage == {
        "agents": 1,
        "agents_live": 1,
        "agents_ended": 0,
        "task_ids": ["a_live"],
        "since_s": 10.0,
    }


def test_background_usage_counts_agent_that_ended_in_window_and_nested_agents() -> None:
    from untether.runners.claude import _background_usage

    state = ClaudeStreamState()
    state.prev_result_at = time.monotonic()
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _updated("a1", "completed"))  # ended after the previous result
    nested = {
        **_started_agent("n1", "toolu_n"),
        "owned_by_subagent": True,
    }
    _feed(state, nested)
    usage = _background_usage(state)
    assert usage is not None
    assert usage["agents"] == 2
    assert usage["agents_live"] == 1 and usage["agents_ended"] == 1
    assert sorted(usage["task_ids"]) == ["a1", "n1"]


def test_background_usage_none_without_agents() -> None:
    from untether.runners.claude import _background_usage

    state = ClaudeStreamState()
    _feed(state, _started_bash("b1", "toolu_b"))
    _feed(state, _tool_use("Monitor", "toolu_m", {"command": "tail -f x"}))
    _feed(state, _started_bash("m1", "toolu_m", desc="monitor"))
    assert _background_usage(state) is None


def test_background_usage_first_result_has_no_since() -> None:
    from untether.runners.claude import _background_usage

    state = ClaudeStreamState()
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _updated("a1", "completed"))
    usage = _background_usage(state)
    assert usage is not None
    assert usage["since_s"] is None and usage["agents_ended"] == 1


# ── #1950: rapid background completions before the main reply ends ──────────


def test_1950_rapid_task_ending_in_followup_carries_into_next_wake_turn() -> None:
    """#1950: after Batch 1 finishes, Turn 3 (followup) launches a rapid
    background task that completes after Turn 3's last model request (before
    Turn 3's result). Turn 3 stays a plain followup and Turn 4 carries the
    task's heading, id and origin turn; a late repeat is already_announced."""
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(state, _started_bash("a1", "toolu_a1", desc="batch one"))
    _feed(state, _result("batch one started"))
    _feed(state, _updated("a1", "completed"))
    _feed(state, _notification("a1", "toolu_a1", "completed"))
    _feed(state, _init())
    _feed(state, _result("batch one done"))
    assert "a1" in state.announced_task_ids

    # Turn 3: user follow-up launches rapid b2, which finishes while Turn 3's
    # final request is in flight (after tool_result bumped turn_model_requests).
    state.injected_commands["cmd-3"] = time.monotonic()
    state.pending_command_uuid = "cmd-3"
    _feed(state, _init())
    assert state.turn == 3 and state.turn_reason == "followup"
    _feed(
        state,
        _tool_use(
            "Bash", "toolu_b2", {"command": "pytest -q", "run_in_background": True}
        ),
    )
    _feed(state, _tool_result("toolu_b2"))
    _feed(state, _started_bash("b2", "toolu_b2", desc="Run quick tests"))
    _feed(state, _snapshot())
    _feed(state, _updated("b2", "completed"))
    _feed(state, _notification("b2", "toolu_b2", "completed"))
    assert state.turn_ended_tasks == []
    _feed(state, _text("msg_3_final", "Started quick tests in the background."))
    t3_events = _feed(state, _result("Started quick tests in the background."))
    (t3_done,) = [e for e in t3_events if getattr(e, "phase", None) == "completed"]
    assert t3_done.reason == "followup"
    assert "tasks" not in t3_done.detail
    assert [t[:2] for t in state.pending_late_tasks] == [("b2", "Run quick tests")]

    # Turn 4: CLI opens wake turn unnamed; completion carries b2 honestly.
    _feed(state, _init())
    assert state.turn_reason == "unknown"
    t4_events = _feed(state, _result("All 12 tests passed."))
    (t4_done,) = [e for e in t4_events if getattr(e, "phase", None) == "completed"]
    assert t4_done.reason == "task_finished"
    assert t4_done.detail["tasks"] == ["Run quick tests"]
    assert t4_done.detail["task_ids"] == ["b2"]
    assert t4_done.detail["origin_turn"] == 3
    assert t4_done.detail["retro_attributed"] is True
    assert "b2" in state.announced_task_ids

    # A late repeat notification for b2 is flagged already_announced.
    _feed(state, _notification("b2", "toolu_b2", "completed"))
    t5_events = _feed(state, _init())
    (t5_start,) = [e for e in t5_events if getattr(e, "phase", None) == "started"]
    assert t5_start.reason == "task_finished"
    assert t5_start.detail.get("already_announced") is True


def test_1950_rapid_task_ending_in_turn_one_carries_into_wake_turn() -> None:
    """#1950 (no prior panel): a rapid task completing during Turn 1 after its
    last request carries into Turn 2 so Turn 2 gets the task-finished heading."""
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(
        state,
        _tool_use(
            "Agent",
            "toolu_b1",
            {"description": "Quick audit", "run_in_background": True},
        ),
    )
    _feed(state, _tool_result("toolu_b1"))
    _feed(state, _started_agent("b1", "toolu_b1"))
    _feed(state, _snapshot())
    _feed(state, _updated("b1", "completed"))
    _feed(state, _notification("b1", "toolu_b1", "completed"))
    _feed(state, _text("msg_1_final", "Started audit in the background."))
    _feed(state, _result("Started audit in the background."))
    assert state.completed_turns == 1
    assert [t[:2] for t in state.pending_late_tasks] == [("b1", "Research the thing")]

    _feed(state, _init())
    assert state.turn_reason == "unknown"
    t2_events = _feed(state, _result("Audit clean."))
    (t2_done,) = [e for e in t2_events if getattr(e, "phase", None) == "completed"]
    assert t2_done.reason == "task_finished"
    assert t2_done.detail["tasks"] == ["Research the thing"]
    assert t2_done.detail["task_ids"] == ["b1"]
    assert t2_done.detail["origin_turn"] == 1
    assert t2_done.detail["retro_attributed"] is True
    assert "b1" in state.announced_task_ids


def test_1950_rapid_task_seen_before_later_request_is_not_deferred() -> None:
    """A task that ended before a subsequent model request in Turn 1 was
    already seen by Turn 1 — only a sibling that ended after the last request
    carries into Turn 2."""
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(
        state,
        _tool_use("Bash", "toolu_1", {"command": "lint", "run_in_background": True}),
    )
    _feed(state, _tool_result("toolu_1"))
    _feed(state, _started_bash("b1", "toolu_1", desc="lint"))
    _feed(state, _started_bash("b2", "toolu_2", desc="tests"))
    # b1 finishes BEFORE the next tool_result sends Req 3.
    _feed(state, _updated("b1", "completed"))
    read_call = _tool_use("Read", "toolu_r", {"file_path": "a.py"})
    read_call["message"]["id"] = "msg_2"
    _feed(state, read_call)
    _feed(state, _tool_result("toolu_r"))
    # b2 finishes AFTER Req 3 was sent (unseen by Turn 1).
    _feed(state, _updated("b2", "completed"))
    _feed(state, _text("msg_final", "Lint passed; tests still running."))
    _feed(state, _result("Lint passed; tests still running."))

    assert "b1" not in state.announced_task_ids
    assert [t[:2] for t in state.pending_late_tasks] == [("b2", "tests")]

    _feed(state, _init())
    t2_events = _feed(state, _result("Tests passed."))
    (t2_done,) = [e for e in t2_events if getattr(e, "phase", None) == "completed"]
    assert t2_done.reason == "task_finished"
    assert t2_done.detail["tasks"] == ["tests"]
    assert t2_done.detail["task_ids"] == ["b2"]


def test_1950_idle_notification_clears_pending_rapid_task_without_duplicate() -> None:
    """If the rapid task's notification arrives while idle after its launching
    turn, Turn 4 opens directly as ``task_finished`` (not already_announced)
    and a later ``unknown`` turn does not re-carry it."""
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(state, _started_bash("b1", "toolu_b1", desc="quick check"))
    _feed(state, _updated("b1", "completed"))
    _feed(state, _result("started"))
    assert [t[:2] for t in state.pending_late_tasks] == [("b1", "quick check")]

    _feed(state, _notification("b1", "toolu_b1", "completed"))
    t2_start_events = _feed(state, _init())
    (t2_start,) = [e for e in t2_start_events if getattr(e, "phase", None) == "started"]
    assert t2_start.reason == "task_finished"
    assert "already_announced" not in t2_start.detail
    _feed(state, _result("quick check passed"))

    _feed(state, _init())
    t3_events = _feed(state, _result("something else"))
    (t3_done,) = [e for e in t3_events if getattr(e, "phase", None) == "completed"]
    assert t3_done.reason == "unknown"
    assert "tasks" not in t3_done.detail


def test_1950_revived_task_ending_rapidly_in_followup_carries_continued_label() -> None:
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _result("started"))
    _feed(state, _updated("a1", "completed"))
    _feed(state, _notification("a1", "toolu_a", "completed"))
    _feed(state, _init())
    _feed(state, _result("first finish done"))
    assert "a1" in state.announced_task_ids

    state.injected_commands["cmd-3"] = time.monotonic()
    state.pending_command_uuid = "cmd-3"
    _feed(state, _init())
    _feed(state, _started_agent("a1", "toolu_a2"))  # revival in Turn 3
    assert "a1" not in state.announced_task_ids
    _feed(state, _updated("a1", "completed"))
    _feed(state, _result("rechecking"))

    _feed(state, _init())
    t4_events = _feed(state, _result("recheck done"))
    (t4_done,) = [e for e in t4_events if getattr(e, "phase", None) == "completed"]
    assert t4_done.reason == "task_finished"
    assert t4_done.detail["tasks"] == ["Research the thing (continued)"]
    assert t4_done.detail["task_ids"] == ["a1"]
    assert t4_done.detail["origin_turn"] == 3


def test_1950_task_revived_again_before_turn_close_is_not_deferred() -> None:
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(state, _started_agent("a1", "toolu_a"))
    _feed(state, _updated("a1", "completed"))
    _feed(state, _started_agent("a1", "toolu_a2"))  # live again before result
    _feed(state, _result("still working"))
    assert state.pending_late_tasks == []
    assert "a1" not in state.announced_task_ids


def test_1950_end_revive_end_within_same_turn_clears_stale_end_marker() -> None:
    """#1950 x #801: end -> revive -> end inside the same turn clears the
    earlier end's request marker and label on revival so the revived end
    records the later request count and carries as ``(continued)``."""
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(
        state,
        _tool_use(
            "Agent",
            "toolu_a1",
            {"description": "Research the thing", "run_in_background": True},
        ),
    )
    _feed(state, _tool_result("toolu_a1"))
    _feed(state, _started_agent("a1", "toolu_a1"))
    # First end happens at request 2.
    _feed(state, _updated("a1", "completed"))
    assert state.turn_ended_at_request["a1"] == 2

    # Next request resumes a1 inside the same turn.
    resume_call = _tool_use("SendMessage", "toolu_a2", {"to": "a1"})
    resume_call["message"]["id"] = "msg_2"
    _feed(state, resume_call)
    _feed(state, _tool_result("toolu_a2"))
    _feed(state, _started_agent("a1", "toolu_a2"))
    assert "a1" not in state.turn_ended_at_request
    assert state.turn_bg_ended_tasks == []

    # Revived run ends at request 3 (after Turn 1's last request began).
    _feed(state, _updated("a1", "completed"))
    assert state.turn_ended_at_request["a1"] == state.turn_model_requests == 3
    _feed(state, _text("msg_3", "Sent follow-up to agent."))
    _feed(state, _result("Sent follow-up to agent."))

    assert [t[:2] for t in state.pending_late_tasks] == [
        ("a1", "Research the thing (continued)")
    ]

    _feed(state, _init())
    t2_events = _feed(state, _result("Resumed research finished."))
    (t2_done,) = [e for e in t2_events if getattr(e, "phase", None) == "completed"]
    assert t2_done.reason == "task_finished"
    assert t2_done.detail["tasks"] == ["Research the thing (continued)"]
    assert t2_done.detail["task_ids"] == ["a1"]
    assert t2_done.detail["origin_turn"] == 1


def test_1950_end_revive_end_inside_unknown_wake_turn_retro_attributes_and_defers_revived() -> (
    None
):
    """#1950 x #801: inside an ``unknown`` wake turn, the opening finish still
    retro-attributes Turn 2 even after revival, an unseen revived end carries
    once into Turn 3 as ``(continued)``, and Turn 4 does not repeat it."""
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(state, _started_agent("a1", "toolu_a1"))
    _feed(state, _result("agent started"))
    assert state.completed_turns == 1

    # Turn 2 opens unnamed; a1 ends inside it, then Claude revives a1 and a1
    # ends again after Turn 2's last model request.
    _feed(state, _init())
    assert state.turn_reason == "unknown"
    _feed(state, _snapshot())
    _feed(state, _updated("a1", "completed"))
    resume_call = _tool_use("SendMessage", "toolu_a2", {"to": "a1"})
    resume_call["message"]["id"] = "msg_2"
    _feed(state, resume_call)
    _feed(state, _tool_result("toolu_a2"))
    _feed(state, _started_agent("a1", "toolu_a2"))
    _feed(state, _updated("a1", "completed"))
    _feed(state, _text("msg_3", "Sent it back to recheck."))
    t2_events = _feed(state, _result("Sent it back to recheck."))
    (t2_done,) = [e for e in t2_events if getattr(e, "phase", None) == "completed"]
    assert t2_done.reason == "task_finished"
    assert t2_done.detail.get("retro_attributed") is True
    assert t2_done.detail["tasks"] == ["Research the thing"]
    assert "a1" not in state.announced_task_ids
    assert [t[:2] for t in state.pending_late_tasks] == [
        ("a1", "Research the thing (continued)")
    ]

    # Turn 3 carries the revived finish once; Turn 4 does not retro-attribute again.
    _feed(state, _init())
    t3_events = _feed(state, _result("Recheck passed."))
    (t3_done,) = [e for e in t3_events if getattr(e, "phase", None) == "completed"]
    assert t3_done.reason == "task_finished"
    assert t3_done.detail.get("retro_attributed") is True
    assert t3_done.detail["tasks"] == ["Research the thing (continued)"]
    assert t3_done.detail["task_ids"] == ["a1"]
    assert t3_done.detail["origin_turn"] == 2
    assert "a1" in state.announced_task_ids

    _feed(state, _init())
    t4_events = _feed(state, _result("Nothing else."))
    (t4_done,) = [e for e in t4_events if getattr(e, "phase", None) == "completed"]
    assert t4_done.reason == "unknown"
    assert "retro_attributed" not in t4_done.detail
    assert "tasks" not in t4_done.detail


def test_1950_928_empty_hook_rewake_no_query_stays_quiet_and_defers_unseen_task() -> (
    None
):
    """#1950 x #928: a background task ending during an empty ``hook_rewake``
    no-query turn must NOT turn that silent close into a pushed empty hook
    turn — it stays ``no_query``, restores the hook hint and defers the unseen
    task for its own wake turn."""
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(state, _started_bash("b1", "toolu_b1", desc="quick check"))
    _feed(
        state,
        {
            "type": "system",
            "subtype": "hook_started",
            "hook_id": "h-stop",
            "hook_name": "Stop",
            "hook_event": "Stop",
            "uuid": "u-h-stop",
        },
    )
    _feed(state, _result("started quick check"))
    assert state.completed_turns == 1
    _feed(
        state,
        {
            "type": "system",
            "subtype": "hook_response",
            "hook_id": "h-stop",
            "hook_name": "Stop",
            "hook_event": "Stop",
            "output": "please re-check",
            "stdout": "",
            "stderr": "please re-check",
            "outcome": "error",
            "exit_code": 2,
            "uuid": "u-h-stop-r",
        },
    )
    assert state.hook_rewake_hint is not None

    # Empty no-query tail opens as hook_rewake; b1 ends while it is open.
    open_events = _feed(state, _init())
    (t2_start,) = [e for e in open_events if getattr(e, "phase", None) == "started"]
    assert t2_start.reason == "hook_rewake"
    _feed(state, _updated("b1", "completed"))
    nq_events = _feed(
        state,
        {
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
        },
    )
    (t2_done,) = [e for e in nq_events if getattr(e, "phase", None) == "completed"]
    assert t2_done.reason == "no_query"
    assert t2_done.answer == ""
    assert state.completed_turns == 1
    assert state.no_query_results == 1
    assert state.hook_rewake_hint is not None
    assert [t[:2] for t in state.pending_late_tasks] == [("b1", "quick check")]

    # Real hook_rewake turn still consumes the restored hint without dropping b1.
    real_hook_open = _feed(state, _init())
    (t3_start,) = [e for e in real_hook_open if getattr(e, "phase", None) == "started"]
    assert t3_start.reason == "hook_rewake"
    _feed(state, _text("msg_hook", "Hook finding."))
    real_hook_done = _feed(
        state,
        {**_result("Hook finding."), "origin": {"kind": "task-notification"}},
    )
    (t3_done,) = [e for e in real_hook_done if getattr(e, "phase", None) == "completed"]
    assert t3_done.reason == "hook_rewake"
    assert [t[:2] for t in state.pending_late_tasks] == [("b1", "quick check")]

    # Subsequent unknown wake turn carries the deferred rapid task cleanly.
    _feed(state, _init())
    t4_events = _feed(state, _result("Quick check passed."))
    (t4_done,) = [e for e in t4_events if getattr(e, "phase", None) == "completed"]
    assert t4_done.reason == "task_finished"
    assert t4_done.detail["tasks"] == ["quick check"]
    assert t4_done.detail["task_ids"] == ["b1"]
    assert t4_done.detail["origin_turn"] == 1


def test_1950_stale_deferred_rapid_task_past_carry_window_expires() -> None:
    """#1950 x #825: a deferred rapid task older than ``_LATE_TASK_CARRY_S``
    expires rather than attributing an unrelated later ``unknown`` turn."""
    from untether.runners.claude import _LATE_TASK_CARRY_S

    state = ClaudeStreamState()
    state.live_mode = True
    _feed(state, _started_bash("b1", "toolu_b1", desc="stale check"))
    _feed(state, _updated("b1", "completed"))
    _feed(state, _result("started"))
    assert [t[:2] for t in state.pending_late_tasks] == [("b1", "stale check")]

    tid, label, at = state.pending_late_tasks[0]
    state.pending_late_tasks = [(tid, label, at - _LATE_TASK_CARRY_S - 1.0)]
    _feed(state, _init())
    t2_events = _feed(state, _result("Unrelated later turn."))
    (t2_done,) = [e for e in t2_events if getattr(e, "phase", None) == "completed"]
    assert t2_done.reason == "unknown"
    assert "tasks" not in t2_done.detail
    assert "b1" not in state.announced_task_ids


def test_1950_scheduled_wakeup_turn_does_not_capture_bg_ends() -> None:
    """#1950: non-wake deferral stays narrowed to Turn 1, ``followup`` and
    ``hook_rewake`` — a real ``scheduled_wakeup`` wake turn does not capture
    background ends into ``turn_bg_ended_tasks`` and leaves the task unclaimed."""
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(state, _started_bash("b1", "toolu_b1", desc="quick check"))
    _feed(
        state,
        _tool_use("ScheduleWakeup", "toolu_wk", {"delaySeconds": 60, "prompt": "WAKE"}),
    )
    _feed(state, _tool_result("toolu_wk"))
    _feed(state, _result("started"))
    assert state.schedule_wakeup_seen is True

    # Real scheduled_wakeup wire pattern (fake_claude_live.scenario_scheduled_wakeup):
    # CLI emits command_lifecycle(started) with an uninjected command_uuid before init.
    _feed(
        state,
        {
            "type": "command_lifecycle",
            "command_uuid": "wake-cmd-1",
            "state": "started",
        },
    )
    open_events = _feed(state, _init())
    (t2_start,) = [e for e in open_events if getattr(e, "phase", None) == "started"]
    assert t2_start.reason == "scheduled_wakeup"
    assert "source" not in t2_start.detail
    assert state.turn_reason == "scheduled_wakeup"
    assert state.wake_chain_turns == 1

    _feed(state, _updated("b1", "completed"))
    assert state.turn_bg_ended_tasks == []
    assert state.turn_ended_tasks == []
    assert "b1" not in state.announced_task_ids

    t2_events = _feed(state, _result("tick"))
    (t2_done,) = [e for e in t2_events if getattr(e, "phase", None) == "completed"]
    assert t2_done.reason == "scheduled_wakeup"
    assert "tasks" not in t2_done.detail
    assert state.pending_late_tasks == []
    assert "b1" not in state.announced_task_ids


def test_1950_revived_end_task_updated_then_task_notification_does_not_double_carry() -> (
    None
):
    """#1950 x #801: ``_end_task`` guards duplicate end events for the same
    revived completion (``task_updated`` followed by ``task_notification`` both
    mid-turn and idle post-turn), so a revived task never double-carries."""
    # Case 1: revived -> task_updated -> task_notification inside the same turn.
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(state, _started_agent("a1", "toolu_a1"))
    _feed(state, _result("started"))
    _feed(state, _updated("a1", "completed"))
    _feed(state, _notification("a1", "toolu_a1", "completed"))
    _feed(state, _init())
    _feed(state, _result("first finish done"))

    state.injected_commands["cmd-3"] = time.monotonic()
    state.pending_command_uuid = "cmd-3"
    _feed(state, _init())
    _feed(state, _started_agent("a1", "toolu_a2"))  # revival
    _feed(state, _updated("a1", "completed"))
    _feed(state, _notification("a1", "toolu_a2", "completed"))  # duplicate end
    assert state.turn_bg_ended_tasks == [("a1", "Research the thing (continued)")]
    _feed(state, _result("rechecking"))
    assert [t[:2] for t in state.pending_late_tasks] == [
        ("a1", "Research the thing (continued)")
    ]

    _feed(state, _init())
    t4_events = _feed(state, _result("recheck done"))
    (t4_done,) = [e for e in t4_events if getattr(e, "phase", None) == "completed"]
    assert t4_done.reason == "task_finished"
    assert t4_done.detail["tasks"] == ["Research the thing (continued)"]
    assert t4_done.detail["task_ids"] == ["a1"]
    assert "a1" in state.announced_task_ids

    _feed(state, _init())
    t5_events = _feed(state, _result("nothing else"))
    (t5_done,) = [e for e in t5_events if getattr(e, "phase", None) == "completed"]
    assert t5_done.reason == "unknown"
    assert "tasks" not in t5_done.detail

    # Case 2: revived -> task_updated mid-turn -> result -> idle task_notification.
    state2 = ClaudeStreamState()
    state2.live_mode = True
    _feed(state2, _started_agent("a1", "toolu_a1"))
    _feed(state2, _updated("a1", "completed"))
    _feed(state2, _started_agent("a1", "toolu_a2"))  # revival in Turn 1
    _feed(state2, _updated("a1", "completed"))
    _feed(state2, _result("rechecking"))
    assert [t[:2] for t in state2.pending_late_tasks] == [
        ("a1", "Research the thing (continued)")
    ]

    _feed(state2, _notification("a1", "toolu_a2", "completed"))
    t2_open = _feed(state2, _init())
    (t2_start,) = [e for e in t2_open if getattr(e, "phase", None) == "started"]
    assert t2_start.reason == "task_finished"
    assert t2_start.detail["tasks"] == ["Research the thing (continued)"]
    assert "already_announced" not in t2_start.detail
    _feed(state2, _result("recheck done"))

    _feed(state2, _init())
    t3_events = _feed(state2, _result("nothing else"))
    (t3_done,) = [e for e in t3_events if getattr(e, "phase", None) == "completed"]
    assert t3_done.reason == "unknown"
    assert "tasks" not in t3_done.detail


@pytest.mark.parametrize(
    "wake_origin",
    [{"kind": "task-notification"}, None],
    ids=["task_notification", "missing_origin"],
)
def test_1950_human_origin_unknown_result_does_not_steal_or_consume_pending_late_task(
    wake_origin: dict[str, str] | None,
) -> None:
    """#1950 x #825: a non-empty ``unknown`` result with explicit
    ``origin.kind == "human"`` within ``_LATE_TASK_CARRY_S`` must not steal a
    pending late task's heading or reply anchor, mark it announced, or consume
    ``pending_late_tasks``; the real wake turn (``task-notification`` or
    missing-origin fallback) still carries it cleanly."""
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(state, _started_bash("b1", "toolu_b1", desc="quick check"))
    _feed(state, _updated("b1", "completed"))
    _feed(state, _result("started"))
    assert [t[:2] for t in state.pending_late_tasks] == [("b1", "quick check")]

    _feed(state, _init())
    _feed(state, _text("msg_human", "Direct reply to user."))
    t2_events = _feed(
        state,
        {**_result("Direct reply to user."), "origin": {"kind": "human"}},
    )
    (t2_done,) = [e for e in t2_events if getattr(e, "phase", None) == "completed"]
    assert t2_done.reason == "unknown"
    assert t2_done.ok is True
    assert t2_done.answer == "Direct reply to user."
    assert "tasks" not in t2_done.detail
    assert "task_ids" not in t2_done.detail
    assert "origin_turn" not in t2_done.detail
    assert "retro_attributed" not in t2_done.detail
    assert state.completed_turns == 2
    assert "b1" not in state.announced_task_ids
    assert [t[:2] for t in state.pending_late_tasks] == [("b1", "quick check")]

    _feed(state, _init())
    wake_result = _result("Quick check passed.")
    if wake_origin is not None:
        wake_result["origin"] = wake_origin
    t3_events = _feed(state, wake_result)
    (t3_done,) = [e for e in t3_events if getattr(e, "phase", None) == "completed"]
    assert t3_done.reason == "task_finished"
    assert t3_done.detail["tasks"] == ["quick check"]
    assert t3_done.detail["task_ids"] == ["b1"]
    assert t3_done.detail["origin_turn"] == 1
    assert t3_done.detail["retro_attributed"] is True
    assert "b1" in state.announced_task_ids
    assert state.pending_late_tasks == []


def test_1950_human_origin_aborted_and_hook_rewake_preserve_accounting_and_pending_tasks() -> (
    None
):
    """#1950 x #806 x #928: an aborted ``origin.kind == "human"`` result keeps
    its ``terminal_reason`` and turn accounting without consuming
    ``pending_late_tasks``; a carried ``hook_rewake`` turn still recovers via
    ``origin.kind == "task-notification"`` without consuming pending work; and
    the real wake turn afterwards carries the deferred task cleanly."""
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(state, _started_bash("b1", "toolu_b1", desc="quick check"))
    _feed(state, _updated("b1", "completed"))
    _feed(state, _result("started"))
    assert [t[:2] for t in state.pending_late_tasks] == [("b1", "quick check")]

    # Aborted human-origin unknown turn keeps #806 accounting and leaves b1 pending.
    _feed(state, _init())
    t2_events = _feed(
        state,
        {
            **_result("Partial reply."),
            "origin": {"kind": "human"},
            "terminal_reason": "aborted_streaming",
        },
    )
    (t2_done,) = [e for e in t2_events if getattr(e, "phase", None) == "completed"]
    assert t2_done.reason == "unknown"
    assert t2_done.usage is not None
    assert t2_done.usage["terminal_reason"] == "aborted_streaming"
    assert state.completed_turns == 2
    assert "b1" not in state.announced_task_ids
    assert [t[:2] for t in state.pending_late_tasks] == [("b1", "quick check")]

    # Carried stale hook_rewake hint recovers on task-notification origin without
    # consuming b1 from pending_late_tasks.
    state.hook_rewake_hint = ("Stop", "Stop", time.monotonic() - 30.0)
    open_events = _feed(state, _init())
    (t3_start,) = [e for e in open_events if getattr(e, "phase", None) == "started"]
    assert t3_start.reason == "unknown"
    _feed(state, _text("msg_hook", "Hook finding."))
    t3_events = _feed(
        state,
        {**_result("Hook finding."), "origin": {"kind": "task-notification"}},
    )
    (t3_done,) = [e for e in t3_events if getattr(e, "phase", None) == "completed"]
    assert t3_done.reason == "hook_rewake"
    assert t3_done.detail["hook_event"] == "Stop"
    assert t3_done.detail["retro_attributed"] is True
    assert state.completed_turns == 3
    assert "b1" not in state.announced_task_ids
    assert [t[:2] for t in state.pending_late_tasks] == [("b1", "quick check")]

    # Subsequent task-notification wake carries b1 cleanly.
    _feed(state, _init())
    t4_events = _feed(
        state,
        {**_result("Quick check passed."), "origin": {"kind": "task-notification"}},
    )
    (t4_done,) = [e for e in t4_events if getattr(e, "phase", None) == "completed"]
    assert t4_done.reason == "task_finished"
    assert t4_done.detail["tasks"] == ["quick check"]
    assert t4_done.detail["task_ids"] == ["b1"]
    assert t4_done.detail["origin_turn"] == 1
    assert t4_done.detail["retro_attributed"] is True
    assert "b1" in state.announced_task_ids
    assert state.pending_late_tasks == []


def test_1950_unknown_wake_reviving_pending_task_retains_heading_while_running() -> (
    None
):
    """#1950 (a): when a task ends after the last model request (deferred into
    ``pending_late_tasks``) and its own ``unknown`` wake turn revives the same
    id before a non-empty ``task-notification`` reply while the revived task
    stays running, the wake retains the old completion's ``task_finished``
    heading and original ``origin_turn``, keeps ``pending_late_tasks`` pruned,
    and leaves the revived run unannounced for its own later completion."""
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(state, _started_agent("a1", "toolu_a1"))
    _feed(state, _updated("a1", "completed"))
    _feed(state, _result("started"))
    assert [t[:2] for t in state.pending_late_tasks] == [("a1", "Research the thing")]

    _feed(state, _init())
    assert state.turn_reason == "unknown"
    _feed(state, _started_agent("a1", "toolu_a2"))  # revives a1; stays running
    assert state.pending_late_tasks == []
    assert has_live_background_work(state) is True

    _feed(state, _text("msg_2", "Initial findings in; resumed agent for follow-up."))
    t2_events = _feed(
        state,
        {
            **_result("Initial findings in; resumed agent for follow-up."),
            "origin": {"kind": "task-notification"},
        },
    )
    (t2_done,) = [e for e in t2_events if getattr(e, "phase", None) == "completed"]
    assert t2_done.reason == "task_finished"
    assert t2_done.detail["tasks"] == ["Research the thing"]
    assert t2_done.detail["task_ids"] == ["a1"]
    assert t2_done.detail["origin_turn"] == 1
    assert t2_done.detail["retro_attributed"] is True
    assert "a1" not in state.announced_task_ids
    assert state.pending_late_tasks == []
    assert state.turn_revived_pending_tasks == []
    assert has_live_background_work(state) is True

    # Revived gen-1 run finishes later while idle and announces as (continued).
    _feed(state, _updated("a1", "completed"))
    _feed(state, _notification("a1", "toolu_a2", "completed"))
    t3_open = _feed(state, _init())
    (t3_start,) = [e for e in t3_open if getattr(e, "phase", None) == "started"]
    assert t3_start.reason == "task_finished"
    assert t3_start.detail["tasks"] == ["Research the thing (continued)"]
    assert t3_start.detail["task_ids"] == ["a1"]
    assert t3_start.detail["origin_turn"] == 2
    assert "already_announced" not in t3_start.detail


def test_1950_revived_pending_task_guards_human_ambiguous_expired_and_followup() -> (
    None
):
    """#1950 (a) negatives: reviving a pending task inside an ``unknown`` turn
    prunes ``pending_late_tasks`` membership and refuses attribution on explicit
    ``origin.kind == "human"``, ambiguous missing-origin, expired (>120 s)
    timestamps, empty replies, or revival inside a ``followup`` turn — while
    leaving un-revived sibling pending entries intact on human turns."""
    from untether.runners.claude import _LATE_TASK_CARRY_S

    # 1. Explicit human-origin unknown turn revives a1 (b1 remains pending).
    s_human = ClaudeStreamState()
    s_human.live_mode = True
    _feed(s_human, _started_agent("a1", "toolu_a1"))
    _feed(s_human, _started_bash("b1", "toolu_b1", desc="sibling check"))
    _feed(s_human, _updated("a1", "completed"))
    _feed(s_human, _updated("b1", "completed"))
    _feed(s_human, _result("started both"))
    assert [t[:2] for t in s_human.pending_late_tasks] == [
        ("a1", "Research the thing"),
        ("b1", "sibling check"),
    ]
    _feed(s_human, _init())
    _feed(s_human, _started_agent("a1", "toolu_a2"))
    assert [t[:2] for t in s_human.pending_late_tasks] == [("b1", "sibling check")]
    t2_human = _feed(
        s_human,
        {**_result("Resumed per your request."), "origin": {"kind": "human"}},
    )
    (h_done,) = [e for e in t2_human if getattr(e, "phase", None) == "completed"]
    assert h_done.reason == "unknown"
    assert "tasks" not in h_done.detail
    assert s_human.turn_revived_pending_tasks == []
    assert [t[:2] for t in s_human.pending_late_tasks] == [("b1", "sibling check")]
    # Next task-notification wake carries only un-revived b1, never pruned a1.
    _feed(s_human, _init())
    t3_human = _feed(
        s_human,
        {**_result("Sibling finished."), "origin": {"kind": "task-notification"}},
    )
    (h3_done,) = [e for e in t3_human if getattr(e, "phase", None) == "completed"]
    assert h3_done.reason == "task_finished"
    assert h3_done.detail["task_ids"] == ["b1"]

    # 2. Ambiguous missing-origin unknown turn revives a1 -> stays unknown, pruned.
    s_ambig = ClaudeStreamState()
    s_ambig.live_mode = True
    _feed(s_ambig, _started_agent("a1", "toolu_a1"))
    _feed(s_ambig, _updated("a1", "completed"))
    _feed(s_ambig, _result("started"))
    _feed(s_ambig, _init())
    _feed(s_ambig, _started_agent("a1", "toolu_a2"))
    t2_ambig = _feed(s_ambig, _result("Resumed without origin."))
    (a_done,) = [e for e in t2_ambig if getattr(e, "phase", None) == "completed"]
    assert a_done.reason == "unknown"
    assert "tasks" not in a_done.detail
    assert s_ambig.pending_late_tasks == []
    assert s_ambig.turn_revived_pending_tasks == []

    # 3. Expired pending entry (> _LATE_TASK_CARRY_S) is pruned even on task-notification.
    s_exp = ClaudeStreamState()
    s_exp.live_mode = True
    _feed(s_exp, _started_agent("a1", "toolu_a1"))
    _feed(s_exp, _updated("a1", "completed"))
    _feed(s_exp, _result("started"))
    tid, label, at = s_exp.pending_late_tasks[0]
    s_exp.pending_late_tasks = [(tid, label, at - _LATE_TASK_CARRY_S - 1.0)]
    _feed(s_exp, _init())
    _feed(s_exp, _started_agent("a1", "toolu_a2"))
    assert s_exp.turn_revived_pending_tasks == []
    t2_exp = _feed(
        s_exp,
        {**_result("Late wake."), "origin": {"kind": "task-notification"}},
    )
    (e_done,) = [e for e in t2_exp if getattr(e, "phase", None) == "completed"]
    assert e_done.reason == "unknown"
    assert "tasks" not in e_done.detail

    # 4. Revival during a followup turn prunes pending_late_tasks (does not park).
    s_fup = ClaudeStreamState()
    s_fup.live_mode = True
    _feed(s_fup, _started_agent("a1", "toolu_a1"))
    _feed(s_fup, _updated("a1", "completed"))
    _feed(s_fup, _result("started"))
    s_fup.injected_commands["cmd-2"] = time.monotonic()
    s_fup.pending_command_uuid = "cmd-2"
    _feed(s_fup, _init())
    _feed(s_fup, _started_agent("a1", "toolu_a2"))
    assert s_fup.pending_late_tasks == []
    assert s_fup.turn_revived_pending_tasks == []
    _feed(s_fup, _result("resumed in followup"))
    _feed(s_fup, _init())
    t3_fup = _feed(
        s_fup,
        {**_result("Later unknown turn."), "origin": {"kind": "task-notification"}},
    )
    (f3_done,) = [e for e in t3_fup if getattr(e, "phase", None) == "completed"]
    assert f3_done.reason == "unknown"
    assert "tasks" not in f3_done.detail


def test_1950_unknown_wake_reviving_pending_task_keeps_new_finish_independent() -> None:
    """#1950 (a): if an ``unknown`` wake revives a deferred pending task AND the
    revived run also finishes unseen inside that same turn, the old completion
    still labels a ``task-notification`` wake while the new gen-1 finish is
    deferred independently into ``pending_late_tasks`` for Turn 3 — and on an
    explicit ``origin.kind == "human"`` turn, the old completion is refused
    without losing the independent new gen-1 finish."""
    # Case 1: task-notification wake carries gen 0 and defers gen 1 for Turn 3.
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(state, _started_agent("a1", "toolu_a1"))
    _feed(state, _updated("a1", "completed"))
    _feed(state, _result("started"))

    _feed(state, _init())
    resume_call = _tool_use("SendMessage", "toolu_a2", {"to": "a1"})
    resume_call["message"]["id"] = "msg_2"
    _feed(state, resume_call)
    _feed(state, _tool_result("toolu_a2"))
    _feed(state, _started_agent("a1", "toolu_a2"))
    _feed(state, _updated("a1", "completed"))
    _feed(state, _text("msg_3", "Gen 0 done; resumed for recheck."))
    t2_events = _feed(
        state,
        {
            **_result("Gen 0 done; resumed for recheck."),
            "origin": {"kind": "task-notification"},
        },
    )
    (t2_done,) = [e for e in t2_events if getattr(e, "phase", None) == "completed"]
    assert t2_done.reason == "task_finished"
    assert t2_done.detail["tasks"] == ["Research the thing"]
    assert t2_done.detail["task_ids"] == ["a1"]
    assert t2_done.detail["origin_turn"] == 1
    assert "a1" not in state.announced_task_ids
    assert [t[:2] for t in state.pending_late_tasks] == [
        ("a1", "Research the thing (continued)")
    ]

    _feed(state, _init())
    t3_events = _feed(
        state,
        {**_result("Recheck passed."), "origin": {"kind": "task-notification"}},
    )
    (t3_done,) = [e for e in t3_events if getattr(e, "phase", None) == "completed"]
    assert t3_done.reason == "task_finished"
    assert t3_done.detail["tasks"] == ["Research the thing (continued)"]
    assert t3_done.detail["task_ids"] == ["a1"]
    assert t3_done.detail["origin_turn"] == 2
    assert "a1" in state.announced_task_ids

    # Case 2: human-origin unknown turn refuses gen 0 but still defers gen 1.
    state2 = ClaudeStreamState()
    state2.live_mode = True
    _feed(state2, _started_agent("a1", "toolu_a1"))
    _feed(state2, _updated("a1", "completed"))
    _feed(state2, _result("started"))

    _feed(state2, _init())
    _feed(state2, _started_agent("a1", "toolu_a2"))
    _feed(state2, _updated("a1", "completed"))
    t2_h = _feed(
        state2,
        {**_result("Resumed per human prompt."), "origin": {"kind": "human"}},
    )
    (t2_h_done,) = [e for e in t2_h if getattr(e, "phase", None) == "completed"]
    assert t2_h_done.reason == "unknown"
    assert "tasks" not in t2_h_done.detail
    assert [t[:2] for t in state2.pending_late_tasks] == [
        ("a1", "Research the thing (continued)")
    ]

    _feed(state2, _init())
    t3_h = _feed(
        state2,
        {**_result("Recheck passed."), "origin": {"kind": "task-notification"}},
    )
    (t3_h_done,) = [e for e in t3_h if getattr(e, "phase", None) == "completed"]
    assert t3_h_done.reason == "task_finished"
    assert t3_h_done.detail["tasks"] == ["Research the thing (continued)"]
    assert t3_h_done.detail["task_ids"] == ["a1"]
    assert t3_h_done.detail["origin_turn"] == 2


def test_1950_task_generations_capture_reported_generation_across_mid_turn_revival() -> (
    None
):
    """#1950 (b): ``TurnEvent.detail["task_generations"]`` records the reported
    generation for idle-notification, mid-turn retro-attributed, and carried
    wake turns even when the task revives and finishes gen 1 during that wake,
    while the next wake reports gen 1 with the reviving turn's origin."""
    # Path 1: idle task_notification opens Turn 2 at gen 0; Turn 2 revives and
    # finishes a1 gen 1 -> Turn 2 still reports gen 0, Turn 3 reports gen 1.
    s1 = ClaudeStreamState()
    s1.live_mode = True
    _feed(s1, _started_agent("a1", "toolu_a1"))
    _feed(s1, _result("started"))
    _feed(s1, _updated("a1", "completed"))
    _feed(s1, _notification("a1", "toolu_a1", "completed"))
    t2_open = _feed(s1, _init())
    (t2_start,) = [e for e in t2_open if getattr(e, "phase", None) == "started"]
    assert t2_start.detail["task_generations"] == {"a1": 0}
    _feed(s1, _started_agent("a1", "toolu_a2"))
    _feed(s1, _updated("a1", "completed"))
    t2_done_evts = _feed(
        s1,
        {**_result("Gen 0 report."), "origin": {"kind": "task-notification"}},
    )
    (t2_done,) = [e for e in t2_done_evts if getattr(e, "phase", None) == "completed"]
    assert t2_done.detail["task_generations"] == {"a1": 0}
    assert t2_done.detail["origin_turn"] == 1
    _feed(s1, _init())
    t3_done_evts = _feed(
        s1,
        {**_result("Gen 1 report."), "origin": {"kind": "task-notification"}},
    )
    (t3_done,) = [e for e in t3_done_evts if getattr(e, "phase", None) == "completed"]
    assert t3_done.detail["task_generations"] == {"a1": 1}
    assert t3_done.detail["origin_turn"] == 2

    # Path 2: unknown wake retro-attributes mid-turn gen-0 end, then revives and
    # finishes gen 1 -> Turn 2 still reports gen 0 and origin_turn 1.
    s2 = ClaudeStreamState()
    s2.live_mode = True
    _feed(s2, _started_agent("a1", "toolu_a1"))
    _feed(s2, _result("started"))
    _feed(s2, _init())
    _feed(s2, _updated("a1", "completed"))
    _feed(s2, _started_agent("a1", "toolu_a2"))
    _feed(s2, _updated("a1", "completed"))
    t2_u = _feed(
        s2,
        {**_result("Gen 0 report."), "origin": {"kind": "task-notification"}},
    )
    (t2_u_done,) = [e for e in t2_u if getattr(e, "phase", None) == "completed"]
    assert t2_u_done.detail["task_generations"] == {"a1": 0}
    assert t2_u_done.detail["origin_turn"] == 1
    _feed(s2, _init())
    t3_u = _feed(
        s2,
        {**_result("Gen 1 report."), "origin": {"kind": "task-notification"}},
    )
    (t3_u_done,) = [e for e in t3_u if getattr(e, "phase", None) == "completed"]
    assert t3_u_done.detail["task_generations"] == {"a1": 1}
    assert t3_u_done.detail["origin_turn"] == 2

    # Path 3: deferred gen-0 finish carried when unknown wake revives a1 ->
    # Turn 2 reports gen 0 and origin_turn 1; Turn 3 reports gen 1.
    s3 = ClaudeStreamState()
    s3.live_mode = True
    _feed(s3, _started_agent("a1", "toolu_a1"))
    _feed(s3, _updated("a1", "completed"))
    _feed(s3, _result("started"))
    _feed(s3, _init())
    _feed(s3, _started_agent("a1", "toolu_a2"))
    _feed(s3, _updated("a1", "completed"))
    t2_c = _feed(
        s3,
        {**_result("Gen 0 report."), "origin": {"kind": "task-notification"}},
    )
    (t2_c_done,) = [e for e in t2_c if getattr(e, "phase", None) == "completed"]
    assert t2_c_done.detail["task_generations"] == {"a1": 0}
    assert t2_c_done.detail["origin_turn"] == 1
    _feed(s3, _init())
    t3_c = _feed(
        s3,
        {**_result("Gen 1 report."), "origin": {"kind": "task-notification"}},
    )
    (t3_c_done,) = [e for e in t3_c if getattr(e, "phase", None) == "completed"]
    assert t3_c_done.detail["task_generations"] == {"a1": 1}
    assert t3_c_done.detail["origin_turn"] == 2


def test_1950_retro_attributed_wake_consumes_deferred_snapshot_task_preventing_later_misattribution() -> (
    None
):
    """#1950: task A is deferred after a Turn 1 snapshot while B stays running;
    in Turn 2's ``unknown`` wake, B also finishes so retro-attribution runs.
    Turn 2 must consume and attribute A alongside B (preserving age, origin
    and generations) so A does not linger pending and get misattributed to a
    later unrelated ``unknown`` answer."""
    from untether.runners.claude import _LATE_TASK_CARRY_S

    # Case 1: task-notification wake consumes A alongside B; Turn 3 stays unknown.
    state = ClaudeStreamState()
    state.live_mode = True
    _feed(state, _started_bash("a1", "toolu_a1", desc="task A"))
    _feed(state, _started_bash("b1", "toolu_b1", desc="task B"))
    # Turn 1 snapshot drops A (unseen end) while B stays live.
    _feed(state, _snapshot(("b1", "local_bash", "task B")))
    _feed(state, _result("started A and B"))
    assert [t[:2] for t in state.pending_late_tasks] == [("a1", "task A")]

    # Turn 2: unknown wake for A; B also finishes mid-turn.
    _feed(state, _init())
    assert state.turn_reason == "unknown"
    _feed(state, _snapshot())
    _feed(state, _updated("b1", "completed"))
    _feed(state, _text("msg_2", "Both A and B finished."))
    t2_evts = _feed(
        state,
        {**_result("Both A and B finished."), "origin": {"kind": "task-notification"}},
    )
    (t2_done,) = [e for e in t2_evts if getattr(e, "phase", None) == "completed"]
    assert t2_done.reason == "task_finished"
    assert t2_done.detail["tasks"] == ["task A", "task B"]
    assert t2_done.detail["task_ids"] == ["a1", "b1"]
    assert t2_done.detail["origin_turn"] == 1
    assert t2_done.detail["task_generations"] == {"a1": 0, "b1": 0}
    assert t2_done.detail["retro_attributed"] is True
    assert state.pending_late_tasks == []
    assert {"a1", "b1"} <= state.announced_task_ids

    # Turn 3: later unrelated unknown answer must NOT steal A.
    _feed(state, _init())
    t3_evts = _feed(state, _result("Unrelated later reply."))
    (t3_done,) = [e for e in t3_evts if getattr(e, "phase", None) == "completed"]
    assert t3_done.reason == "unknown"
    assert "tasks" not in t3_done.detail

    # Case 2: missing-origin fallback also consumes unexpired A alongside B.
    s_none = ClaudeStreamState()
    s_none.live_mode = True
    _feed(s_none, _started_bash("a1", "toolu_a1", desc="task A"))
    _feed(s_none, _started_bash("b1", "toolu_b1", desc="task B"))
    _feed(s_none, _snapshot(("b1", "local_bash", "task B")))
    _feed(s_none, _result("started"))
    _feed(s_none, _init())
    _feed(s_none, _updated("b1", "completed"))
    t2_none = _feed(s_none, _result("A and B done."))
    (t2_n_done,) = [e for e in t2_none if getattr(e, "phase", None) == "completed"]
    assert t2_n_done.detail["task_ids"] == ["a1", "b1"]
    assert s_none.pending_late_tasks == []

    # Case 3: expired A (> _LATE_TASK_CARRY_S) is pruned without polluting B's heading.
    s_exp = ClaudeStreamState()
    s_exp.live_mode = True
    _feed(s_exp, _started_bash("a1", "toolu_a1", desc="stale A"))
    _feed(s_exp, _started_bash("b1", "toolu_b1", desc="task B"))
    _feed(s_exp, _snapshot(("b1", "local_bash", "task B")))
    _feed(s_exp, _result("started"))
    tid, label, at = s_exp.pending_late_tasks[0]
    s_exp.pending_late_tasks = [(tid, label, at - _LATE_TASK_CARRY_S - 1.0)]
    _feed(s_exp, _init())
    _feed(s_exp, _updated("b1", "completed"))
    t2_exp = _feed(
        s_exp,
        {**_result("B finished."), "origin": {"kind": "task-notification"}},
    )
    (t2_e_done,) = [e for e in t2_exp if getattr(e, "phase", None) == "completed"]
    assert t2_e_done.detail["task_ids"] == ["b1"]
    assert "a1" not in s_exp.announced_task_ids
    assert s_exp.pending_late_tasks == []


def test_1950_retro_attributed_wake_preserves_human_empty_unrelated_and_same_id_generations() -> (
    None
):
    """#1950 negatives: retro-attribution alongside ``turn_ended_tasks`` keeps
    deferred A pending on explicit ``origin.kind == "human"`` turns, empty or
    zero-turn results, and unrelated ``task_finished`` turns; and preserves
    distinct same-ID generations (both real mid-turn revival and conflicting
    pending generations)."""
    # 1. Explicit human-origin Turn 2 (with B ending mid-turn) leaves A pending.
    s_h = ClaudeStreamState()
    s_h.live_mode = True
    _feed(s_h, _started_bash("a1", "toolu_a1", desc="task A"))
    _feed(s_h, _started_bash("b1", "toolu_b1", desc="task B"))
    _feed(s_h, _snapshot(("b1", "local_bash", "task B")))
    _feed(s_h, _result("started"))
    _feed(s_h, _init())
    _feed(s_h, _updated("b1", "completed"))
    t2_h = _feed(s_h, {**_result("Human answer."), "origin": {"kind": "human"}})
    (h_done,) = [e for e in t2_h if getattr(e, "phase", None) == "completed"]
    assert h_done.detail["task_ids"] == ["b1"]
    assert "a1" not in s_h.announced_task_ids
    assert [t[:2] for t in s_h.pending_late_tasks] == [("a1", "task A")]
    _feed(s_h, _init())
    t3_h = _feed(
        s_h,
        {**_result("Task A finished."), "origin": {"kind": "task-notification"}},
    )
    (h3_done,) = [e for e in t3_h if getattr(e, "phase", None) == "completed"]
    assert h3_done.detail["task_ids"] == ["a1"]

    # 2. Empty / num_turns=0 Turn 2 (with B ending mid-turn) leaves A pending.
    s_e = ClaudeStreamState()
    s_e.live_mode = True
    _feed(s_e, _started_bash("a1", "toolu_a1", desc="task A"))
    _feed(s_e, _started_bash("b1", "toolu_b1", desc="task B"))
    _feed(s_e, _snapshot(("b1", "local_bash", "task B")))
    _feed(s_e, _result("started"))
    _feed(s_e, _init())
    _feed(s_e, _updated("b1", "completed"))
    t2_e = _feed(
        s_e,
        {
            **_result(""),
            "num_turns": 0,
            "origin": {"kind": "task-notification"},
        },
    )
    (e_done,) = [e for e in t2_e if getattr(e, "phase", None) == "completed"]
    assert e_done.detail["task_ids"] == ["b1"]
    assert [t[:2] for t in s_e.pending_late_tasks] == [("a1", "task A")]

    # 3. Same-ID generation: A@0 deferred, Turn 2 revives A and finishes A@1 unseen
    # while B@0 also ends mid-turn -> Turn 2 labels [A@0, B@0], defers A@1 for Turn 3.
    s_gen = ClaudeStreamState()
    s_gen.live_mode = True
    _feed(s_gen, _started_agent("a1", "toolu_a1"))
    _feed(s_gen, _started_bash("b1", "toolu_b1", desc="task B"))
    _feed(s_gen, _snapshot(("b1", "local_bash", "task B")))
    _feed(s_gen, _result("started"))
    _feed(s_gen, _init())
    _feed(s_gen, _started_agent("a1", "toolu_a2"))  # revives A -> gen 1
    _feed(s_gen, _updated("a1", "completed"))  # A@1 unseen -> turn_bg_ended_tasks
    _feed(s_gen, _updated("b1", "completed"))  # B@0 -> turn_ended_tasks
    t2_g = _feed(
        s_gen,
        {**_result("A gen 0 and B done."), "origin": {"kind": "task-notification"}},
    )
    (g2_done,) = [e for e in t2_g if getattr(e, "phase", None) == "completed"]
    assert g2_done.detail["task_ids"] == ["a1", "b1"]
    assert g2_done.detail["task_generations"] == {"a1": 0, "b1": 0}
    assert g2_done.detail["origin_turn"] == 1
    assert "a1" not in s_gen.announced_task_ids
    assert "b1" in s_gen.announced_task_ids
    assert [t[:2] for t in s_gen.pending_late_tasks] == [
        ("a1", "Research the thing (continued)")
    ]
    _feed(s_gen, _init())
    t3_g = _feed(
        s_gen,
        {**_result("A gen 1 done."), "origin": {"kind": "task-notification"}},
    )
    (g3_done,) = [e for e in t3_g if getattr(e, "phase", None) == "completed"]
    assert g3_done.detail["task_ids"] == ["a1"]
    assert g3_done.detail["task_generations"] == {"a1": 1}
    assert g3_done.detail["origin_turn"] == 2

    # 4. Unrelated task_finished turn opened by B's idle notification keeps A pending.
    s_tf = ClaudeStreamState()
    s_tf.live_mode = True
    _feed(s_tf, _started_bash("a1", "toolu_a1", desc="task A"))
    _feed(s_tf, _started_bash("b1", "toolu_b1", desc="task B"))
    _feed(s_tf, _snapshot(("b1", "local_bash", "task B")))
    _feed(s_tf, _result("started"))
    _feed(s_tf, _updated("b1", "completed"))
    _feed(s_tf, _notification("b1", "toolu_b1", "completed"))
    _feed(s_tf, _init())
    _feed(s_tf, {**_result("B finished."), "origin": {"kind": "task-notification"}})
    assert [t[:2] for t in s_tf.pending_late_tasks] == [("a1", "task A")]

    # 5. Conflicting same-ID generation in pending_late_tasks stays pending rather
    # than colliding with turn_ended_tasks's distinct generation.
    s_conf = ClaudeStreamState()
    s_conf.live_mode = True
    _feed(s_conf, _started_agent("a1", "toolu_a1"))
    _feed(s_conf, _result("started"))
    _feed(s_conf, _init())
    _feed(s_conf, _updated("a1", "completed"))  # turn_ended_meta["a1"] = (1, 0)
    s_conf.pending_late_tasks = [
        ("a1", "Research the thing (continued)", time.monotonic())
    ]
    s_conf.pending_late_task_meta = {"a1": (2, 1)}
    t2_conf = _feed(
        s_conf,
        {**_result("Gen 0 finished."), "origin": {"kind": "task-notification"}},
    )
    (c2_done,) = [e for e in t2_conf if getattr(e, "phase", None) == "completed"]
    assert c2_done.detail["task_generations"] == {"a1": 0}
    assert [t[:2] for t in s_conf.pending_late_tasks] == [
        ("a1", "Research the thing (continued)")
    ]
