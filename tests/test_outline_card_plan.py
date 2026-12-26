"""#1835, #1308: the Pause & Outline card shows the plan its Approve carries
out, and text or plans from earlier in the session never stand in for it."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

import anyio
import pytest

from tests import test_exitplanmode_plan_approval as _epm
from tests.telegram_fakes import FakeTransport as _LoopTransport
from tests.test_exec_bridge import _KeyboardPresenter, _make_edits
from untether.model import Action, ActionEvent
from untether.runners import claude as claude_mod
from untether.runners.claude import _DISCUSS_APPROVED, _OUTLINE_PENDING

pytestmark = pytest.mark.anyio

SID = _epm.SID
_exit = _epm._exit_plan_mode
_tap = _epm._tap
_clear_registries = _epm._clear_registries


def _plan(name: str) -> str:
    return f"## Plan {name}\n\n1. Create {name}.txt\n2. Delete old-{name}.txt\n" * 6


def _shown(events: list[Any]) -> Any:
    (event,) = [e for e in events if isinstance(e, ActionEvent) and _is_hold(e)]
    return event.action.detail.get("outline_full_text")


def _is_hold(event: ActionEvent) -> bool:
    return event.action.detail.get("request_type") == "DiscussApproval"


def _say(state: Any, text: str) -> None:
    _epm._feed(
        state,
        {
            "type": "assistant",
            "message": {
                "id": "m",
                "role": "assistant",
                "model": "claude",
                "content": [{"type": "text", "text": text}],
            },
        },
    )


def _next_turn(state: Any) -> None:
    claude_mod._open_followup_turn(state, state.factory)


@pytest.mark.parametrize("verdict", ["approve", "deny"])
async def test_1835_outline_card_shows_the_waiting_plan(verdict: str) -> None:
    """The issue's sequence: earlier plan cards, then Pause & Outline."""
    state, _ = _epm._live_session()
    _exit(state, "r-bravo", _plan("bravo"))
    await _tap(verdict, "r-bravo")
    _exit(state, "r-golf", _plan("golf"))
    await _tap("discuss", "r-golf")
    assert _shown(_exit(state, "r-hotel", _plan("hotel"))) == _plan("hotel")
    await _tap("approve", "r-hotel")
    assert state.last_exitplanmode_plan == _plan("hotel")


async def test_1835_each_round_shows_its_own_plan() -> None:
    state, _ = _epm._live_session()
    _exit(state, "r1", _plan("one"))
    await _tap("discuss", "r1")
    assert _shown(_exit(state, "r2", _plan("two"))) == _plan("two")
    await _tap("chat", "r2")
    _exit(state, "r3", _plan("three"))
    await _tap("discuss", "r3")
    assert _shown(_exit(state, "r4", _plan("four"))) == _plan("four")


async def test_1835_card_shows_the_plan_file_not_a_stale_input(tmp_path: Path) -> None:
    """The CLI can send the previous plan as ``input.plan`` (#793); Approve
    carries out what is in the plan file."""
    state, _ = _epm._live_session()
    _exit(state, "r1", _plan("old"))
    await _tap("discuss", "r1")
    state.plan_file_path = str(tmp_path / ".claude" / "plans" / "p.md")
    state.plan_file_content = _plan("new")
    assert _shown(_exit(state, "r2", _plan("old"))) == _plan("new")


async def test_1308_text_from_before_the_tap_is_no_outline() -> None:
    """A long analysis, then a retry with no outline and no plan input."""
    state, _ = _epm._live_session()
    _say(state, "x" * 500)
    _exit(state, "r1", "")
    await _tap("discuss", "r1")
    events = _exit(state, "r2", "")
    assert [rid for rid, _ in state.auto_deny_queue] == ["r2"]
    assert _shown(events) is None
    # Text written after the tap does count.
    _say(state, "o" * 300)
    assert _shown(_exit(state, "r3", "")) == "o" * 300


async def test_1308_outline_request_and_text_end_with_their_turn() -> None:
    state, _ = _epm._live_session()
    _exit(state, "r1", "")
    await _tap("discuss", "r1")
    _say(state, "o" * 300)
    _next_turn(state)  # "approved, go ahead" still belongs to the request
    assert SID in _OUTLINE_PENDING
    assert state.outline_text is None and state.max_text_len_since_cooldown == 0
    _next_turn(state)
    assert SID not in _OUTLINE_PENDING
    # An ordinary plan card again, not an outline hold.
    assert not [e for e in _exit(state, "r2", _plan("x")) if _is_hold(e)]


async def test_1835_da_approval_covers_only_the_plan_on_the_card() -> None:
    state, _ = _epm._live_session()
    _exit(state, "r1", _plan("one"))
    await _tap("discuss", "r1")
    assert _shown(_exit(state, "r2", "delete old.txt")) == "delete old.txt"
    assert [rid for rid, _ in state.auto_deny_queue] == ["r2"]
    await _tap("approve", f"da:{SID}")
    assert SID in _DISCUSS_APPROVED
    # Another plan: not approved, it gets a card of its own.
    events = _exit(state, "r3", _plan("two"))
    assert state.auto_approve_queue == []
    assert [e.action.detail["request_id"] for e in events if e.action.detail] == ["r3"]
    assert "r3" in claude_mod._REQUEST_TO_SESSION
    assert SID not in _DISCUSS_APPROVED  # used up
    _exit(state, "r4", "delete old.txt")
    assert state.auto_approve_queue == []


@pytest.mark.parametrize("plan", ["delete old.txt", ""])
async def test_1835_da_approval_still_covers_the_shown_plan(plan: str) -> None:
    """The same plan again (or, on a CLI without plan input, none on either)."""
    state, _ = _epm._live_session()
    _exit(state, "r1", plan)
    await _tap("discuss", "r1")
    _exit(state, "r2", plan)
    await _tap("approve", f"da:{SID}")
    assert _exit(state, "r3", plan) == []
    assert state.auto_approve_queue == ["r3"]


# ── the bridge sends the outline ────────────────────────────────────────────


def _hold(n: int, phase: str = "started") -> ActionEvent:
    return ActionEvent(
        engine="claude",
        action=Action(
            id=f"claude.discuss_approve.{n}",
            kind="warning",
            title="Plan outline",
            detail={
                "request_type": "DiscussApproval",
                "request_id": f"r{n}",
                "outline_full_text": f"plan {n}",
                "inline_keyboard": {"buttons": [[{"text": "Approve"}]]},
            },
        ),
        phase=phase,  # type: ignore[arg-type]
        ok=True if phase == "completed" else None,
    )


async def _cycles(edits: Any, steps: list[list[ActionEvent]]) -> None:
    async def drive() -> None:
        for step in steps:
            for event in step:
                edits.tracker.note_event(event)
            edits.event_seq += 1
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            await anyio.sleep(0.02)
        edits.signal_send.close()

    async with anyio.create_task_group() as tg:
        tg.start_soon(edits.run)
        tg.start_soon(drive)


async def test_1835_a_second_outline_in_one_turn_sends_its_own_text() -> None:
    """No repaint fell between the two, so the buttons never disappeared."""
    transport, presenter = _LoopTransport(), _KeyboardPresenter()
    edits = _make_edits(transport, presenter)
    presenter.set_approval_buttons()
    await _cycles(edits, [[_hold(1)], [_hold(1, "completed"), _hold(2)]])
    assert [c["message"].text.strip() for c in transport.send_calls] == [
        "plan 1",
        "plan 2",
    ]
    assert all(
        len(c["message"].extra["reply_markup"]["inline_keyboard"]) > 1
        for c in transport.send_calls
    )


async def test_1835_the_outline_never_carries_another_requests_buttons() -> None:
    """A tool approval ranks first: the outline waits for its own buttons."""
    transport, presenter = _LoopTransport(), _KeyboardPresenter()
    edits = _make_edits(transport, presenter)
    presenter.set_approval_buttons()

    def bash(phase: str) -> ActionEvent:
        return ActionEvent(
            engine="claude",
            action=Action(
                id="claude.control.9",
                kind="warning",
                title="Bash",
                detail={"inline_keyboard": {"buttons": [[{"text": "Run"}]]}},
            ),
            phase=phase,  # type: ignore[arg-type]
            ok=True if phase == "completed" else None,
        )

    def outlines() -> list[str]:
        texts = [c["message"].text.strip() for c in transport.send_calls]
        return [t for t in texts if t.startswith("plan")]

    seen: list[list[str]] = []
    real = edits.tracker.note_event

    def note(event: ActionEvent) -> Any:
        seen.append(outlines())
        return real(event)

    edits.tracker.note_event = note
    await _cycles(edits, [[bash("started"), _hold(1)], [bash("completed")]])
    assert seen[-1] == []  # not while the Bash buttons were showing
    assert outlines() == ["plan 1"]
