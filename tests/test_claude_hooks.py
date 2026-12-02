"""#812: hook lifecycle frames (``--include-hook-events``) — pairing, the
async-hook hold predicate, and rewake attribution.

Frame shapes are the CLI 2.1.284 ones from
``docs/findings/2026-09-29-claude-rc14-cli-surface.md`` §A2/§A3.
"""

from __future__ import annotations

import time
from typing import Any

import msgspec
import pytest
from structlog.testing import capture_logs

from untether.events import EventFactory
from untether.model import TurnEvent
from untether.runners import claude as claude_mod
from untether.runners.claude import (
    ClaudeStreamState,
    has_live_background_work,
    has_pending_async_hooks,
    release_settled_async_hooks,
    translate_claude_event,
)
from untether.schemas import claude as claude_schema

SID = "sess-hooks"


def _state(*, live: bool = True) -> tuple[ClaudeStreamState, EventFactory]:
    state = ClaudeStreamState()
    factory = state.factory  # its resume is set by the first ``init``
    state.live_mode = live
    return state, factory


def _decode(obj: dict[str, Any]) -> claude_schema.StreamJsonMessage:
    obj.setdefault("session_id", SID)
    return claude_schema.decode_stream_json_line(msgspec.json.encode(obj))


def _feed(
    state: ClaudeStreamState, factory: EventFactory, *objs: dict[str, Any]
) -> list[Any]:
    out: list[Any] = []
    for obj in objs:
        out.extend(
            translate_claude_event(
                _decode(obj), title="claude", state=state, factory=factory
            )
        )
    return out


def _started(hook_id: str, event: str, name: str | None = None) -> dict[str, Any]:
    return {
        "type": "system",
        "subtype": "hook_started",
        "hook_id": hook_id,
        "hook_name": name or event,
        "hook_event": event,
        "uuid": f"u-{hook_id}",
    }


def _response(
    hook_id: str,
    event: str,
    *,
    outcome: str = "success",
    exit_code: int | None = 0,
    stderr: str = "",
    name: str | None = None,
) -> dict[str, Any]:
    obj: dict[str, Any] = {
        "type": "system",
        "subtype": "hook_response",
        "hook_id": hook_id,
        "hook_name": name or event,
        "hook_event": event,
        "output": stderr,
        "stdout": "",
        "stderr": stderr,
        "outcome": outcome,
        "uuid": f"u-{hook_id}-r",
    }
    if exit_code is not None:
        obj["exit_code"] = exit_code
    return obj


def _progress(hook_id: str, event: str) -> dict[str, Any]:
    return {
        "type": "system",
        "subtype": "hook_progress",
        "hook_id": hook_id,
        "hook_name": event,
        "hook_event": event,
        "stdout": "x" * 10_000,
        "stderr": "",
        "output": "x" * 10_000,
    }


def _init() -> dict[str, Any]:
    return {"type": "system", "subtype": "init", "model": "claude-fake"}


def _text(msg: str) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {
            "id": f"m-{msg}",
            "role": "assistant",
            "model": "claude-fake",
            "content": [{"type": "text", "text": msg}],
        },
    }


def _result(answer: str, *, origin: Any = None) -> dict[str, Any]:
    obj: dict[str, Any] = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "duration_ms": 10,
        "duration_api_ms": 9,
        "num_turns": 1,
        "result": answer,
        "total_cost_usd": 0.01,
    }
    if origin is not None:
        obj["origin"] = origin
    return obj


def _first_turn(state: ClaudeStreamState, factory: EventFactory, *hooks: str) -> None:
    """Turn 1 ends with the given Stop-style hooks still pending."""
    _feed(state, factory, _init(), _text("done"))
    _feed(state, factory, *(_started(h, "Stop") for h in hooks))
    _feed(state, factory, _result("done"))
    assert state.completed_turns == 1
    assert not state.turn_open


def test_hook_started_response_pairing() -> None:
    state, factory = _state()
    _feed(state, factory, _init(), _started("h1", "PreToolUse"))
    assert set(state.pending_hooks) == {"h1"}
    assert state.pending_hooks["h1"].event == "PreToolUse"
    assert state.pending_hooks["h1"].turn == 1
    _feed(state, factory, _progress("h1", "PreToolUse"))
    assert set(state.pending_hooks) == {"h1"}  # progress changes nothing
    _feed(state, factory, _response("h1", "PreToolUse"))
    assert state.pending_hooks == {}
    assert state.hooks_started == 1
    # A response for a hook never seen (or already paired) is harmless.
    _feed(state, factory, _response("h1", "PreToolUse"), _response("zz", "Stop"))
    assert state.pending_hooks == {}


def test_hook_started_while_idle_belongs_to_the_next_turn() -> None:
    state, factory = _state()
    _first_turn(state, factory)
    _feed(state, factory, _started("h-ups", "UserPromptSubmit"))
    assert state.pending_hooks["h-ups"].turn == 2


def test_sessionstart_and_setup_never_hold() -> None:
    state, factory = _state()
    _feed(
        state,
        factory,
        _started("h-ss", "SessionStart", name="SessionStart:startup"),
        _started("h-setup", "Setup"),
        # No hook_event: the name's prefix identifies it.
        {
            **_started("h-ss2", "SessionStart", name="SessionStart:resume"),
            "hook_event": None,
        },
    )
    assert state.hooks_started == 3
    assert state.pending_hooks == {}
    _feed(state, factory, _init(), _result("done"))
    assert has_pending_async_hooks(state) is False
    # An exit-2 SessionStart response never arms a rewake hint (P2: no turn).
    _feed(
        state,
        factory,
        _response("h-ss", "SessionStart", outcome="error", exit_code=2),
    )
    assert state.hook_rewake_hint is None


def test_pending_hook_holds_and_is_separate_from_background_work() -> None:
    state, factory = _state()
    _first_turn(state, factory, "h-stop")
    assert has_pending_async_hooks(state) is True
    # D-1: hooks are not background tasks (footers, #777 panel, #346 gate).
    assert has_live_background_work(state) is False
    assert claude_mod.background_task_summary(state) is None
    _feed(state, factory, _response("h-stop", "Stop"))
    assert has_pending_async_hooks(state) is False


def _age(state: ClaudeStreamState, **ages: float) -> float:
    """Backdate hooks' ``started_at``; returns the shared ``now``."""
    now = time.monotonic()
    for hook_id, age in ages.items():
        hook = state.pending_hooks.get(hook_id) or state.expired_hooks[hook_id]
        hook.started_at = now - age
    return now


def test_release_with_no_hook_process_defers_and_still_pairs() -> None:
    """Plain ``async`` hooks: the CLI withholds their response while idle.
    With no hook process left (the caller's decision) they are deferred —
    no hold, not reported as cut short at a close — and still pair when
    the response finally lands."""
    state, factory = _state()
    _first_turn(state, factory, "h-plain", "h-young")
    now = _age(state, **{"h-plain": 5.0, "h-young": 0.2})
    moved = release_settled_async_hooks(state, now=now)
    assert [h.hook_id for h in moved] == ["h-plain"]
    assert set(state.deferred_hooks) == {"h-plain"}
    # Too young to judge: its process may not be visible yet.
    assert has_pending_async_hooks(state) is True
    assert [h.hook_id for h in claude_mod._hooks_outstanding(state)] == ["h-young"]
    _feed(state, factory, _response("h-young", "Stop"))
    assert has_pending_async_hooks(state) is False
    # The withheld response lands at the next turn / teardown.
    _feed(state, factory, _response("h-plain", "Stop"))
    assert state.deferred_hooks == {}
    assert release_settled_async_hooks(state) == []


def test_release_also_retires_expired_hooks_silently() -> None:
    """No hook process left: an expired hook is finished too — it leaves
    the close candidates without being reported as released."""
    state, factory = _state()
    state.async_hook_max_hold_s = 5.0
    _first_turn(state, factory, "h-a", "h-b")
    _age(state, **{"h-a": 6.0, "h-b": 6.5})
    with capture_logs():
        assert has_pending_async_hooks(state) is False
    assert set(state.expired_hooks) == {"h-a", "h-b"}
    assert release_settled_async_hooks(state) == []
    assert state.expired_hooks == {}
    assert set(state.deferred_hooks) == {"h-a", "h-b"}
    assert claude_mod._hooks_outstanding(state) == []


def test_no_per_hook_binding_left() -> None:
    """271bb96 bound live hook shells to hooks by spawn time; hooks started
    in the same ms made it release a still-running asyncRewake hook. The
    hold is all-or-nothing again — nothing on a hook records a process."""
    assert not hasattr(claude_mod, "release_finished_async_hooks")
    assert not hasattr(claude_mod, "_HOOK_BIND_WINDOW_S")
    assert "pid" not in claude_mod.PendingHook.__slots__
    assert "unmatched_since" not in claude_mod.PendingHook.__slots__


def test_deferred_hook_exit_2_still_arms_the_rewake_hint() -> None:
    state, factory = _state()
    _first_turn(state, factory, "h-stop")
    now = _age(state, **{"h-stop": 5.0})
    release_settled_async_hooks(state, now=now)
    assert "h-stop" in state.deferred_hooks
    _feed(state, factory, _response("h-stop", "Stop", outcome="error", exit_code=2))
    assert state.hook_rewake_hint is not None
    assert state.deferred_hooks == {}


def test_kill_switch_off_never_holds() -> None:
    state, factory = _state()
    state.hold_for_async_hooks = False
    _first_turn(state, factory, "h-stop")
    assert state.pending_hooks  # still tracked (fallback grace / notice)
    assert has_pending_async_hooks(state) is False


def test_hold_expires_once_for_the_whole_hold() -> None:
    """All or nothing: an older unpaired hook past the bound doesn't expire
    on its own — any of them could be the running one — so the hold lasts
    until the NEWEST is past it, then one WARN covers every unpaired hook,
    labelled by the live hook processes, not the candidates."""
    state, factory = _state()
    state.async_hook_max_hold_s = 5.0
    _feed(state, factory, _started("h-ups", "UserPromptSubmit"))
    _first_turn(state, factory, "h-stop", "h-young")
    _age(state, **{"h-ups": 9.0, "h-stop": 6.0, "h-young": 1.0})
    state.live_hook_processes = 1
    with capture_logs() as logs:
        assert has_pending_async_hooks(state) is True  # h-young still in bound
    assert [e for e in logs if e["event"] == "claude.hook.hold_expired"] == []
    assert set(state.pending_hooks) == {"h-ups", "h-stop", "h-young"}
    _age(state, **{"h-young": 5.0})
    with capture_logs() as logs:
        assert has_pending_async_hooks(state) is False
        assert has_pending_async_hooks(state) is False  # nothing left to log
    expired = [e for e in logs if e["event"] == "claude.hook.hold_expired"]
    assert len(expired) == 1
    assert expired[0]["log_level"] == "warning"
    assert expired[0]["live_hook_processes"] == 1
    assert expired[0]["pending_hooks"] == 3
    assert expired[0]["hook_events"] == ["Stop", "UserPromptSubmit"]
    assert sorted(expired[0]["hook_ids"]) == ["h-stop", "h-ups", "h-young"]
    assert expired[0]["held_s"] >= 9.0
    assert expired[0]["max_hold_s"] == 5.0
    assert state.pending_hooks == {}
    assert set(state.expired_hooks) == {"h-ups", "h-stop", "h-young"}
    # A late response for an expired hook still clears it.
    _feed(state, factory, _response("h-stop", "Stop"))
    assert "h-stop" not in state.expired_hooks


def test_hold_expiry_unreadable_process_table_logs_none() -> None:
    state, factory = _state()
    state.async_hook_max_hold_s = 5.0
    _first_turn(state, factory, "h-stop")
    _age(state, **{"h-stop": 6.0})
    with capture_logs() as logs:
        assert has_pending_async_hooks(state) is False
    expired = [e for e in logs if e["event"] == "claude.hook.hold_expired"]
    assert len(expired) == 1 and expired[0]["live_hook_processes"] is None


def test_hold_bound_zero_disables_the_hold() -> None:
    state, factory = _state()
    state.async_hook_max_hold_s = 0.0
    _first_turn(state, factory, "h-stop")
    assert has_pending_async_hooks(state) is False


def test_rewake_hint_ttl_and_clear_on_turn_open() -> None:
    state, factory = _state()
    _first_turn(state, factory, "h-stop")
    with capture_logs() as logs:
        events = _feed(
            state,
            factory,
            _response("h-stop", "Stop", outcome="error", exit_code=2, stderr="x"),
        )
    assert events == []
    assert state.hook_rewake_hint is not None
    assert state.hook_rewake_hint[:2] == ("Stop", "Stop")
    assert any(e["event"] == "claude.hook.rewake_signal" for e in logs)
    with capture_logs() as logs:
        events = _feed(state, factory, _started("h-ups", "UserPromptSubmit"), _init())
    opened = [e for e in events if isinstance(e, TurnEvent)]
    assert len(opened) == 1
    assert opened[0].reason == "hook_rewake"
    assert opened[0].detail == {"hook": "Stop", "hook_event": "Stop"}
    assert state.hook_rewake_hint is None  # spent on open
    assert any(
        e["event"] == "claude.turn.hook_rewake" and e["attributed"] == "open"
        for e in logs
    )
    events = _feed(
        state,
        factory,
        _text("finding"),
        _result("finding", origin={"kind": "task-notification"}),
    )
    done = [e for e in events if isinstance(e, TurnEvent) and e.phase == "completed"]
    assert done[0].reason == "hook_rewake"


def test_stale_hint_is_cleared_and_retro_attributed_at_result() -> None:
    state, factory = _state()
    _first_turn(state, factory, "h-stop")
    _feed(state, factory, _response("h-stop", "Stop", outcome="error", exit_code=2))
    assert state.hook_rewake_hint is not None
    name, event, _ts = state.hook_rewake_hint
    # #828: past the 10 s open TTL, inside the 60 s carry TTL.
    state.hook_rewake_hint = (name, event, time.monotonic() - 30.0)
    events = _feed(state, factory, _init())
    assert [e.reason for e in events if isinstance(e, TurnEvent)] == ["unknown"]
    assert state.hook_rewake_hint is None
    with capture_logs() as logs:
        events = _feed(
            state,
            factory,
            _text("finding"),
            _result("finding", origin={"kind": "task-notification"}),
        )
    done = [e for e in events if isinstance(e, TurnEvent) and e.phase == "completed"]
    assert done[0].reason == "hook_rewake"
    assert done[0].detail["hook_event"] == "Stop"
    assert done[0].detail["retro_attributed"] is True
    assert any(
        e["event"] == "claude.turn.hook_rewake" and e["attributed"] == "result"
        for e in logs
    )


def test_retro_needs_task_notification_origin() -> None:
    state, factory = _state()
    _first_turn(state, factory, "h-stop")
    _feed(state, factory, _response("h-stop", "Stop", outcome="error", exit_code=2))
    name, event, _ts = state.hook_rewake_hint  # type: ignore[misc]
    state.hook_rewake_hint = (name, event, time.monotonic() - 30.0)  # #828
    _feed(state, factory, _init(), _text("x"))
    # A non-dict origin must not break decoding or attribute the turn.
    events = _feed(state, factory, _result("x", origin="task-notification"))
    done = [e for e in events if isinstance(e, TurnEvent) and e.phase == "completed"]
    assert done[0].reason == "unknown"
    assert state.turn_hook_hint is None


def test_hint_mid_turn_from_earlier_turn_hook_retro_attributes() -> None:
    """The rewake's exit-2 response lands just after the turn opened."""
    state, factory = _state()
    _first_turn(state, factory, "h-stop")
    _feed(state, factory, _init())  # opens turn 2 as unknown
    # The open turn's own sync Stop hook exiting 2 is NOT a rewake signal —
    # #828: it logs ``blocking_exit``, not ``rewake_signal``...
    with capture_logs() as logs:
        _feed(
            state,
            factory,
            _started("h-own", "Stop"),
            _response("h-own", "Stop", outcome="error", exit_code=2),
        )
    assert state.turn_hook_hint is None
    assert [e["event"] for e in logs if e["event"].startswith("claude.hook.")] == [
        "claude.hook.blocking_exit"
    ]
    # ...but turn 1's async hook is.
    with capture_logs() as logs:
        _feed(state, factory, _response("h-stop", "Stop", outcome="error", exit_code=2))
    assert state.turn_hook_hint is not None
    (signal,) = [e for e in logs if e["event"] == "claude.hook.rewake_signal"]
    assert signal["started_turn"] == 1 and signal["turn_open"] is True
    events = _feed(state, factory, _result("x", origin={"kind": "task-notification"}))
    done = [e for e in events if isinstance(e, TurnEvent) and e.phase == "completed"]
    assert done[0].reason == "hook_rewake"


def test_cancelled_response_logs_info() -> None:
    state, factory = _state()
    _first_turn(state, factory, "h-async")
    with capture_logs() as logs:
        _feed(
            state,
            factory,
            _response("h-async", "PostToolUse", outcome="cancelled", exit_code=1),
        )
    cancelled = [e for e in logs if e["event"] == "claude.hook.cancelled"]
    assert cancelled and cancelled[0]["log_level"] == "info"
    assert state.hook_rewake_hint is None


def test_hook_frames_emit_no_untether_events() -> None:
    # Both before the first result (base path) and inside a live session.
    state, factory = _state()
    frames = [
        _started("h1", "PreToolUse"),
        _progress("h1", "PreToolUse"),
        _response("h1", "PreToolUse"),
        _started("h2", "Stop"),
        {"type": "system", "subtype": "hook_future_thing", "hook_id": "h9"},
    ]
    assert _feed(state, factory, *frames) == []
    _feed(state, factory, _init(), _result("done"))
    assert _feed(state, factory, *frames) == []
    # Non-live (legacy -p) mode too.
    state2, factory2 = _state(live=False)
    assert _feed(state2, factory2, *frames) == []


def test_hook_output_fields_are_not_decoded() -> None:
    event = _decode(_progress("h1", "PreToolUse"))
    assert isinstance(event, claude_schema.StreamSystemMessage)
    assert not hasattr(event, "stdout")
    assert not hasattr(event, "output")
    assert event.hook_id == "h1"


def test_hook_fields_tolerate_shape_drift() -> None:
    state, factory = _state()
    weird = {
        "type": "system",
        "subtype": "hook_response",
        "hook_id": 7,
        "hook_name": ["x"],
        "hook_event": {"a": 1},
        "outcome": 3,
        "exit_code": "2",
    }
    assert _feed(state, factory, weird) == []
    assert state.hook_rewake_hint is None


def test_pending_dict_bounded() -> None:
    state, factory = _state()
    cap = claude_mod._PENDING_HOOKS_MAX
    with capture_logs() as logs:
        _feed(
            state, factory, *(_started(f"h{i}", "PreToolUse") for i in range(cap + 5))
        )
    assert len(state.pending_hooks) == cap
    assert "h0" not in state.pending_hooks  # oldest evicted first
    assert f"h{cap + 4}" in state.pending_hooks
    evicted = [e for e in logs if e["event"] == "claude.hook.pending_evicted"]
    assert len(evicted) == 5
    assert all(e["log_level"] == "debug" for e in evicted)


def test_scan_hook_children_labels_hook_processes(monkeypatch) -> None:
    from untether.utils import proc_diag

    tree = {10: [11], 20: []}
    labels = {11: "stop.sh", 20: None, 10: None}
    monkeypatch.setattr(proc_diag, "find_descendants", lambda pid: tree.get(pid, []))
    monkeypatch.setattr(proc_diag, "hook_script_label", lambda pid: labels.get(pid))
    assert claude_mod._scan_hook_children([10, 20]) == ["stop.sh"]

    def boom(pid: int) -> list[int]:
        raise RuntimeError("proc gone")

    monkeypatch.setattr(proc_diag, "find_descendants", boom)
    assert claude_mod._scan_hook_children([10]) == []  # never raises


def test_session_summary_hook_fields() -> None:
    from types import SimpleNamespace

    from untether.runner_bridge import _hook_summary_fields

    state = ClaudeStreamState()
    state.hooks_started = 7
    state.no_query_results = 2  # #928
    assert _hook_summary_fields(SimpleNamespace(engine_state=state)) == {
        "hooks_started": 7,
        "no_query_results": 2,
    }
    # Other engines (no hook tracking) add nothing.
    assert _hook_summary_fields(SimpleNamespace(engine_state=object())) == {}
    assert _hook_summary_fields(None) == {}


def _cli_scan(children: dict[int, tuple[list[str], int, float]]) -> Any:
    """CLI pid/pgid 4242; children: pid -> (argv, pgid, started_by)."""
    from untether.utils.proc_diag import CliChild, CliScan

    return CliScan(
        cli_pid=4242,
        cli_pgid=4242,
        children={
            pid: CliChild(argv=argv, pgid=pgid, start_id=pid * 7, started_by=start)
            for pid, (argv, pgid, start) in children.items()
        },
    )


@pytest.mark.anyio
async def test_capture_cli_baseline_once_and_unreadable_leaves_none(
    monkeypatch: Any,
) -> None:
    """#812: the baseline (MCP servers up by system/init) is recorded once
    per process, as (pid, start) of the CLI's non-detached children; an
    unreadable table leaves None, so nothing is exempt and the hold errs
    long (bounded)."""
    scans: list[int | None] = []
    tables: list[Any] = [
        None,
        _cli_scan(
            {
                10: (["node", "srv.js"], 4242, 1.0),
                11: (["npm", "exec", "x-mcp"], 4242, 1.0),
                # A hook alive at init (UserPromptSubmit): detached.
                12: (["sleep", "30"], 12, 2.0),
            }
        ),
        _cli_scan({99: (["sleep", "1"], 99, 3.0)}),
    ]

    async def fake_children(pid: int | None) -> Any:
        scans.append(pid)
        return tables[len(scans) - 1]

    monkeypatch.setattr(claude_mod, "_cli_children", fake_children)
    state, _ = _state()
    await claude_mod.capture_cli_baseline(state, 4242)
    assert state.cli_baseline_children is None
    await claude_mod.capture_cli_baseline(state, 4242)
    assert state.cli_baseline_children == frozenset({(10, 70), (11, 77)})
    await claude_mod.capture_cli_baseline(state, 4242)  # already captured
    assert state.cli_baseline_children == frozenset({(10, 70), (11, 77)})
    assert scans == [4242, 4242]
    # The baseline feeds the evidence filter; the hook alive at init counts.
    scans.clear()
    tables[:] = [
        _cli_scan(
            {
                10: (["node", "srv.js"], 4242, 1.0),
                12: (["sleep", "30"], 12, 2.0),
                13: (["sleep", "120"], 13, 5.0),
            }
        )
    ]
    assert sorted(await claude_mod._hook_processes(state, 4242) or []) == [12, 13]


@pytest.mark.anyio
async def test_hook_processes_ignore_children_older_than_the_oldest_hook(
    monkeypatch: Any,
) -> None:
    """#812: ``since`` is the oldest unpaired (pending or expired) hook's
    ``hook_started``; a detached child that started well before it can't be
    any unpaired hook's process."""
    from untether.utils.proc_diag import hook_clock

    now = hook_clock()
    table = _cli_scan(
        {
            20: (["sleep", "600"], 20, now - 120),  # long before any hook
            21: (["sleep", "600"], 21, now - 1),  # the hook
        }
    )

    async def fake_children(pid: int | None) -> Any:
        return table

    monkeypatch.setattr(claude_mod, "_cli_children", fake_children)
    state, _ = _state()
    # No unpaired hook: no timing exemption.
    assert sorted(await claude_mod._hook_processes(state, 4242) or []) == [20, 21]
    state.pending_hooks["h1"] = claude_mod.PendingHook(
        hook_id="h1",
        name="Stop",
        event="Stop",
        started_at=time.monotonic(),
        turn=1,
        started_clock=now - 2,
    )
    assert await claude_mod._hook_processes(state, 4242) == [21]
    # An older expired hook widens the window back.
    state.expired_hooks["h0"] = claude_mod.PendingHook(
        hook_id="h0",
        name="Stop",
        event="Stop",
        started_at=time.monotonic(),
        turn=1,
        started_clock=now - 200,
    )
    assert sorted(await claude_mod._hook_processes(state, 4242) or []) == [20, 21]
    # A hook with no recorded clock start: no timing exemption at all.
    state.expired_hooks.clear()
    state.pending_hooks["h2"] = claude_mod.PendingHook(
        hook_id="h2", name="Stop", event="Stop", started_at=time.monotonic(), turn=1
    )
    assert sorted(await claude_mod._hook_processes(state, 4242) or []) == [20, 21]


def test_hook_started_records_the_shared_clock() -> None:
    """#812: a pending hook's start is also taken on ``hook_clock()`` (the
    clock child start times use; it counts through system sleep)."""
    from untether.utils.proc_diag import hook_clock

    state, factory = _state()
    before = hook_clock()
    _feed(state, factory, _started("h9", "Stop"))
    hook = state.pending_hooks["h9"]
    assert hook.started_clock is not None
    assert before <= hook.started_clock <= hook_clock()


# ── #828: only a hook that outlived its turn is a rewake signal ─────────────


def _hook_logs(logs: list[dict], name: str) -> list[dict]:
    return [e for e in logs if e["event"] == name]


def _idle_denial(state: ClaudeStreamState, factory: EventFactory) -> list[dict]:
    """A background subagent's sync PreToolUse hook denies a Bash call while
    the parent idles (started and answered while idle)."""
    with capture_logs() as logs:
        _feed(
            state,
            factory,
            _started("h-pre", "PreToolUse", name="PreToolUse:Bash"),
            _response(
                "h-pre", "PreToolUse", outcome="error", exit_code=2, stderr="blocked"
            ),
        )
    return logs


def test_idle_subagent_pretooluse_denial_is_not_a_rewake_signal() -> None:
    state, factory = _state()
    _first_turn(state, factory)
    logs = _idle_denial(state, factory)
    assert state.hook_rewake_hint is None
    assert _hook_logs(logs, "claude.hook.rewake_signal") == []
    (blocked,) = _hook_logs(logs, "claude.hook.blocking_exit")
    assert blocked["log_level"] == "info"
    assert blocked["turn_open"] is False and blocked["started_turn"] == 2
    assert blocked["known"] is True and blocked["hook_event"] == "PreToolUse"


def test_denial_then_wake_turn_within_ttl_stays_unknown() -> None:
    state, factory = _state()
    _first_turn(state, factory)
    _idle_denial(state, factory)
    events = _feed(state, factory, _init())
    assert [e.reason for e in events if isinstance(e, TurnEvent)] == ["unknown"]


def test_denial_then_task_notification_turn_is_never_hook_rewake() -> None:
    state, factory = _state()
    _first_turn(state, factory)
    _idle_denial(state, factory)
    _feed(state, factory, _init(), _text("agent done"))
    assert state.turn_hook_hint is None
    events = _feed(
        state, factory, _result("agent done", origin={"kind": "task-notification"})
    )
    done = [e for e in events if isinstance(e, TurnEvent) and e.phase == "completed"]
    assert done[0].reason == "unknown"


def test_followup_userpromptsubmit_blocker_is_not_a_rewake() -> None:
    state, factory = _state()
    _first_turn(state, factory)
    with capture_logs() as logs:
        _feed(
            state,
            factory,
            _started("h-ups", "UserPromptSubmit"),
            _response("h-ups", "UserPromptSubmit", outcome="error", exit_code=2),
        )
    assert state.hook_rewake_hint is None
    assert _hook_logs(logs, "claude.hook.rewake_signal") == []
    assert len(_hook_logs(logs, "claude.hook.blocking_exit")) == 1


def test_unknown_hook_id_exit_2_is_not_a_rewake() -> None:
    state, factory = _state()
    _first_turn(state, factory)
    with capture_logs() as logs:
        _feed(state, factory, _response("zz", "Stop", outcome="error", exit_code=2))
    assert state.hook_rewake_hint is None
    (blocked,) = _hook_logs(logs, "claude.hook.blocking_exit")
    assert blocked["known"] is False and blocked["started_turn"] is None


def test_carry_ttl_drops_an_old_hint() -> None:
    state, factory = _state()
    _first_turn(state, factory, "h-stop")
    _feed(state, factory, _response("h-stop", "Stop", outcome="error", exit_code=2))
    name, event, _ts = state.hook_rewake_hint  # type: ignore[misc]
    state.hook_rewake_hint = (name, event, time.monotonic() - 90.0)
    with capture_logs() as logs:
        events = _feed(state, factory, _init())
    assert [e.reason for e in events if isinstance(e, TurnEvent)] == ["unknown"]
    assert state.turn_hook_hint is None
    (expired,) = _hook_logs(logs, "claude.hook.rewake_hint_expired")
    assert expired["age_s"] >= 90.0
    events = _feed(
        state,
        factory,
        _text("finding"),
        _result("finding", origin={"kind": "task-notification"}),
    )
    done = [e for e in events if isinstance(e, TurnEvent) and e.phase == "completed"]
    assert done[0].reason == "unknown"


# ── #923: a long exit-2 hook that started while idle (a subagent's) ─────────


def _idle_rewake(
    state: ClaudeStreamState, factory: EventFactory, *, held_s: float = 101.0
) -> list[dict]:
    """A background subagent's asyncRewake ``PostToolUse:Bash`` hook (e.g.
    security-guidance's commit review) starts and exits 2 while the parent
    idles, after running ``held_s`` seconds."""
    with capture_logs() as logs:
        _feed(state, factory, _started("h-sub", "PostToolUse", name="PostToolUse:Bash"))
        if held_s:
            _age(state, **{"h-sub": held_s})
        _feed(
            state,
            factory,
            _response(
                "h-sub",
                "PostToolUse",
                outcome="error",
                exit_code=2,
                stderr="R20 finding",
                name="PostToolUse:Bash",
            ),
        )
    return logs


def test_923_idle_started_long_exit_2_labels_the_next_turn() -> None:
    state, factory = _state()
    _first_turn(state, factory)
    logs = _idle_rewake(state, factory)
    assert state.hook_rewake_hint is None  # never the strong (#828) hint
    assert state.hook_idle_rewake_hint is not None
    assert state.hook_idle_rewake_hint[:2] == ("PostToolUse:Bash", "PostToolUse")
    assert _hook_logs(logs, "claude.hook.rewake_signal") == []
    (blocked,) = _hook_logs(logs, "claude.hook.blocking_exit")
    assert blocked["rewake_candidate"] is True
    assert blocked["turn_open"] is False and blocked["started_turn"] == 2
    with capture_logs() as logs:
        events = _feed(state, factory, _init())
    (opened,) = [e for e in events if isinstance(e, TurnEvent)]
    assert opened.reason == "hook_rewake"
    assert opened.detail["hook"] == "PostToolUse:Bash"
    assert opened.detail["hook_event"] == "PostToolUse"
    assert opened.detail["hook_started_idle"] is True
    assert state.hook_idle_rewake_hint is None  # spent on open
    assert state.turn_hook_hint is None  # never carried
    (attributed,) = _hook_logs(logs, "claude.turn.hook_rewake")
    assert attributed["attributed"] == "open_idle"
    assert attributed["held_s"] >= 101.0
    assert attributed["gap_s"] >= 0.0


def test_923_idle_candidate_expires_after_ttl() -> None:
    state, factory = _state()
    _first_turn(state, factory)
    _idle_rewake(state, factory)
    name, event, _ts, held = state.hook_idle_rewake_hint  # type: ignore[misc]
    state.hook_idle_rewake_hint = (name, event, time.monotonic() - 5.0, held)
    with capture_logs() as logs:
        events = _feed(state, factory, _init())
    assert [e.reason for e in events if isinstance(e, TurnEvent)] == ["unknown"]
    assert state.hook_idle_rewake_hint is None
    assert state.turn_hook_hint is None
    (expired,) = _hook_logs(logs, "claude.hook.idle_rewake_hint_expired")
    assert expired["log_level"] == "debug"
    assert expired["age_s"] >= 5.0


def test_923_short_idle_denial_is_not_a_candidate() -> None:
    """#828 parity. Also covers an SDK callback hook's quick denial (#925 G2):
    held < 1 s, so never a candidate."""
    state, factory = _state()
    _first_turn(state, factory)
    logs = _idle_denial(state, factory)
    assert state.hook_idle_rewake_hint is None
    (blocked,) = _hook_logs(logs, "claude.hook.blocking_exit")
    assert blocked["rewake_candidate"] is False
    events = _feed(state, factory, _init())
    assert [e.reason for e in events if isinstance(e, TurnEvent)] == ["unknown"]


@pytest.mark.parametrize("stronger", ["followup", "task_finished"])
def test_923_followup_and_task_finished_outrank_the_candidate(stronger: str) -> None:
    state, factory = _state()
    _first_turn(state, factory)
    _idle_rewake(state, factory)
    assert state.hook_idle_rewake_hint is not None
    if stronger == "followup":
        state.pending_command_uuid = "c1"
        state.injected_commands["c1"] = time.monotonic()
    else:
        state.turn_notifications = ["bg x"]
    events = _feed(state, factory, _init())
    assert [e.reason for e in events if isinstance(e, TurnEvent)] == [stronger]
    assert state.hook_idle_rewake_hint is None
    assert state.turn_hook_hint is None


def test_923_candidate_answered_mid_turn_is_ignored() -> None:
    state, factory = _state()
    _first_turn(state, factory)
    _feed(state, factory, _started("h-sub", "PostToolUse", name="PostToolUse:Bash"))
    assert state.pending_hooks["h-sub"].turn == 2
    _feed(state, factory, _init())  # opens turn 2
    _age(state, **{"h-sub": 5.0})
    with capture_logs() as logs:
        _feed(
            state,
            factory,
            _response(
                "h-sub",
                "PostToolUse",
                outcome="error",
                exit_code=2,
                name="PostToolUse:Bash",
            ),
        )
    assert state.hook_idle_rewake_hint is None
    assert state.turn_hook_hint is None
    (blocked,) = _hook_logs(logs, "claude.hook.blocking_exit")
    assert blocked["rewake_candidate"] is False


def test_923_candidate_never_reaches_result_retro() -> None:
    state, factory = _state()
    _first_turn(state, factory)
    _idle_rewake(state, factory)
    name, event, _ts, held = state.hook_idle_rewake_hint  # type: ignore[misc]
    state.hook_idle_rewake_hint = (name, event, time.monotonic() - 5.0, held)
    _feed(state, factory, _init(), _text("x"))
    events = _feed(state, factory, _result("x", origin={"kind": "task-notification"}))
    done = [e for e in events if isinstance(e, TurnEvent) and e.phase == "completed"]
    assert done[0].reason == "unknown"


def test_923_unknown_hook_id_long_exit_2_is_not_a_candidate() -> None:
    state, factory = _state()
    _first_turn(state, factory)
    with capture_logs() as logs:
        _feed(
            state,
            factory,
            _response("zz", "PostToolUse", outcome="error", exit_code=2),
        )
    assert state.hook_idle_rewake_hint is None
    (blocked,) = _hook_logs(logs, "claude.hook.blocking_exit")
    assert blocked["known"] is False and blocked["rewake_candidate"] is False


# --- #1375: a Stop hook that continues the turn keeps the answer -----------


def _answer(events: list[Any]) -> str:
    done = [
        e
        for e in events
        if getattr(e, "type", None) == "completed"
        or (isinstance(e, TurnEvent) and e.phase == "completed")
    ]
    assert len(done) == 1
    return done[0].answer


def _subagent_text(msg: str) -> dict[str, Any]:
    return {**_text(msg), "parent_tool_use_id": "toolu_agent"}


def _tool_use(tool_id: str) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {
            "id": f"m-{tool_id}",
            "role": "assistant",
            "model": "claude-fake",
            "content": [
                {
                    "type": "tool_use",
                    "id": tool_id,
                    "name": "Bash",
                    "input": {"command": "ls"},
                }
            ],
        },
    }


def _stop_feedback() -> dict[str, Any]:
    return {
        "type": "user",
        "message": {
            "role": "user",
            "content": [{"type": "text", "text": "Stop hook feedback:\nupdate it"}],
        },
    }


def _stop_hook(hook_id: str = "h-stop") -> list[dict[str, Any]]:
    return [_started(hook_id, "Stop"), _response(hook_id, "Stop")]


@pytest.mark.parametrize("live", [True, False])
def test_1375_additional_context_continuation_keeps_the_answer(live: bool) -> None:
    state, factory = _state(live=live)
    with capture_logs() as logs:
        events = _feed(
            state,
            factory,
            _init(),
            _text("ANSWER: 391"),
            *_stop_hook("h1"),
            _text("BOARD UPDATED"),
            *_stop_hook("h2"),
            _result("BOARD UPDATED"),
        )
    assert _answer(events) == "ANSWER: 391\n\nBOARD UPDATED"
    assert _hook_logs(logs, "claude.stop_hook.answer_kept")


def test_1375_block_continuation_keeps_the_answer() -> None:
    state, factory = _state()
    events = _feed(
        state,
        factory,
        _init(),
        _text("ANSWER: 391"),
        _started("h1", "Stop"),
        _response("h1", "Stop", outcome="error", exit_code=2, stderr="update it"),
        _stop_feedback(),
        _text("BOARD UPDATED"),
        _result("BOARD UPDATED"),
    )
    assert _answer(events) == "ANSWER: 391\n\nBOARD UPDATED"


def test_1375_hook_free_stop_is_unchanged() -> None:
    state, factory = _state()
    events = _feed(
        state, factory, _init(), _text("ANSWER"), *_stop_hook(), _result("ANSWER")
    )
    assert _answer(events) == "ANSWER"


def test_1375_result_already_holding_the_answer_is_not_duplicated() -> None:
    state, factory = _state()
    events = _feed(
        state,
        factory,
        _init(),
        _text("ANSWER"),
        *_stop_hook(),
        _text("ANSWER, and the board"),
        _result("ANSWER, and the board"),
    )
    assert _answer(events) == "ANSWER, and the board"


def test_1375_subagent_text_is_neither_snapshot_nor_continuation() -> None:
    state, factory = _state()
    events = _feed(
        state,
        factory,
        _init(),
        _text("ANSWER"),
        _subagent_text("sub before"),
        *_stop_hook(),
        _subagent_text("sub after"),
        _result("ANSWER"),
    )
    assert state.pre_stop_text == "ANSWER"
    assert not state.stop_continued
    assert _answer(events) == "ANSWER"


def test_1375_turn_ending_on_a_tool_use_takes_no_snapshot() -> None:
    state, factory = _state()
    events = _feed(
        state,
        factory,
        _init(),
        _text("Let me check"),
        _tool_use("toolu_1"),
        *_stop_hook(),
        _text("BOARD UPDATED"),
        _result("BOARD UPDATED"),
    )
    assert _answer(events) == "BOARD UPDATED"


def test_1375_live_followup_turn_resets_and_behaves_the_same() -> None:
    state, factory = _state()
    events = _feed(
        state,
        factory,
        _init(),
        _text("A1"),
        *_stop_hook("h1"),
        _text("chore"),
        _result("chore"),
    )
    assert _answer(events) == "A1\n\nchore"
    # Turn 2 opens: nothing carries over from turn 1's snapshot.
    events = _feed(state, factory, _init(), _text("A2"), _result("A2"))
    assert _answer(events) == "A2"
    assert state.pre_stop_text is None
    events = _feed(
        state,
        factory,
        _init(),
        _text("A3"),
        *_stop_hook("h3"),
        _text("chore 3"),
        _result("chore 3"),
    )
    assert _answer(events) == "A3\n\nchore 3"


# --- #1393: a follow-up that restates part of the kept answer ---------------


@pytest.mark.parametrize(
    ("followup", "expected_tail"),
    [
        # Restates the answer's first line, then does the chore.
        ("17 × 23 = 391\n\nBOARD UPDATED", "BOARD UPDATED"),
        # Restates its last line.
        ("BOARD UPDATED\n\n17×20 + 17×3", "BOARD UPDATED"),
        # Nothing but restatement: the kept answer stands alone.
        ("17 × 23 = 391", ""),
        # A line that only resembles the answer is kept.
        ("17 × 23 = 391, and BOARD UPDATED", "17 × 23 = 391, and BOARD UPDATED"),
    ],
)
def test_1393_partial_restatement_is_not_repeated(
    followup: str, expected_tail: str
) -> None:
    answer = "17 × 23 = 391\n\n17×20 + 17×3"
    state, factory = _state()
    events = _feed(
        state,
        factory,
        _init(),
        _text(answer),
        *_stop_hook(),
        _text(followup),
        _result(followup),
    )
    assert _answer(events) == f"{answer}\n\n{expected_tail}".rstrip()


def test_1393_followup_with_a_code_fence_is_left_whole() -> None:
    followup = "```\n17 × 23 = 391\n```\n\nBOARD UPDATED"
    state, factory = _state()
    events = _feed(
        state,
        factory,
        _init(),
        _text("17 × 23 = 391\n\n17×20 + 17×3"),
        *_stop_hook(),
        _text(followup),
        _result(followup),
    )
    assert _answer(events) == f"17 × 23 = 391\n\n17×20 + 17×3\n\n{followup}"


# --- #1446: a follow-up that restates the whole answer, reworded ------------
# Synthetic text shaped like the three nsd cases in the issue (lines,
# length, verbatim lines and similarity), never real chat content.

_TOPICS = [
    "mail relay",
    "status page",
    "docs index",
    "billing export",
    "search widget",
    "image cache",
    "login form",
    "backup job",
    "release notes",
    "contact page",
]
_VERBS = [
    "checked",
    "updated",
    "fixed",
    "moved",
    "renamed",
    "tested",
    "removed",
    "tidied",
]


def _summary(items: int, words: int) -> str:
    out = ["## Summary"]
    for i in range(items):
        filler = " ".join(
            f"{_TOPICS[(i + k) % 10].split()[0]}{k}" for k in range(words)
        )
        out.append(f"- Item {i}: {_VERBS[i % 8]} the {_TOPICS[i % 10]}, {filler}.")
    return "\n".join(out)


def _reword(text: str, verbatim: int, every: int) -> str:
    """Keep the heading and the first ``verbatim`` items; reword the rest by
    swapping every ``every``-th word, as a restated summary does."""
    lines = text.splitlines()
    for n in range(1 + verbatim, len(lines)):
        words = lines[n].split()
        lines[n] = " ".join(
            "plus" if k % every == 0 else w for k, w in enumerate(words)
        )
    return "\n".join(lines)


def _hooked_final(answer: str, followup: str) -> tuple[str, list[Any]]:
    state, factory = _state()
    with capture_logs() as logs:
        events = _feed(
            state,
            factory,
            _init(),
            _text(answer),
            *_stop_hook(),
            _text(followup),
            _result(followup),
        )
    return _answer(events), logs


@pytest.mark.parametrize(
    ("items", "words", "verbatim", "every"),
    [
        (30, 6, 14, 3),  # 30 lines, 14 verbatim, ~0.8 similar (case 1)
        (9, 30, 1, 5),  # 9 long lines, 1 verbatim (case 2)
        (27, 7, 26, 3),  # 27 lines, 26 verbatim (case 3)
    ],
)
def test_1446_reworded_restatement_is_shown_once(
    items: int, words: int, verbatim: int, every: int
) -> None:
    answer = _summary(items, words)
    followup = _reword(answer, verbatim, every) + "\n\nLogged the session notes."
    assert len(answer) + len(followup) > 4096  # the doubled final would split
    final, logs = _hooked_final(answer, followup)
    # The follow-up is the newer, complete version: shown alone, with its
    # new closing line, and short enough for one Telegram message.
    assert final == followup
    assert len(final) < 4096
    kept = _hook_logs(logs, "claude.stop_hook.answer_kept")
    assert kept and kept[0]["restated"] is True


def test_1446_short_new_followup_after_a_long_answer_survives() -> None:
    answer = _summary(30, 6)
    final, logs = _hooked_final(answer, "Also: I fixed the mail relay timeout.")
    assert final == f"{answer}\n\nAlso: I fixed the mail relay timeout."
    assert _hook_logs(logs, "claude.stop_hook.answer_kept")[0]["restated"] is False


def test_1446_partial_restatement_keeps_its_new_lines() -> None:
    answer = _summary(30, 6)
    # Restates (reworded) only the first half, then adds genuinely new items.
    half = "\n".join(_reword(answer, 0, 3).splitlines()[1:16])
    new = "- New: rotated the deploy key.\n- New: closed the stale branch."
    final, _ = _hooked_final(answer, f"{half}\n\n{new}")
    assert final.startswith(answer)
    assert final.endswith(new)


def test_1446_reordered_reworded_restatement_is_shown_once() -> None:
    # Claude also reorders when it restates (the live dev-bot case shared
    # only ~62 % of words in order but ~74 % in any order).
    answer = _summary(30, 6)
    lines = _reword(answer, 0, 4).splitlines()
    followup = "\n".join([lines[0], *reversed(lines[1:])]) + "\n\nLogged."
    final, logs = _hooked_final(answer, followup)
    assert final == followup
    assert _hook_logs(logs, "claude.stop_hook.answer_kept")[0]["restated"] is True


def test_1446_same_template_different_content_is_not_a_restatement() -> None:
    answer = _summary(20, 6)
    other = "\n".join(
        ["## Summary"]
        + [
            f"- Item {i}: {_VERBS[(i + 3) % 8]} the queue worker, shard{i} "
            f"retry{i} window{i} token{i} limit{i} region{i}."
            for i in range(20)
        ]
    )
    final, logs = _hooked_final(answer, other)
    assert final.startswith(answer)
    assert _hook_logs(logs, "claude.stop_hook.answer_kept")[0]["restated"] is False
