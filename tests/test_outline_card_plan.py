"""#1835, #1308: the Pause & Outline card shows the plan its Approve carries
out, and text or plans from earlier in the session never stand in for it."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import Any

import anyio
import pytest

from tests import test_exitplanmode_plan_approval as _epm
from tests.telegram_fakes import FakeTransport as _LoopTransport
from tests.test_exec_bridge import _KeyboardPresenter, _make_edits
from untether.model import Action, ActionEvent
from untether.runners import claude as claude_mod
from untether.runners.claude import _OUTLINE_PENDING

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


def _hold_of(events: list[Any]) -> dict[str, Any]:
    (event,) = [
        e
        for e in events
        if isinstance(e, ActionEvent) and _is_hold(e) and e.phase == "started"
    ]
    return event.action.detail


def _callbacks(detail: dict[str, Any]) -> list[str]:
    rows = detail["inline_keyboard"]["buttons"]
    return [button["callback_data"] for row in rows for button in row]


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


def _persons_turn(state: Any) -> None:
    """The turn that a message from the chat starts in a live session."""
    state.injected_commands["u1"] = 0.0
    state.pending_command_uuid = "u1"
    _next_turn(state)
    assert state.turn_reason == "followup"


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
    _write(state, "w1", tmp_path / ".claude" / "plans" / "p.md", _plan("new"))
    assert _shown(_exit(state, "r2", _plan("old"))) == _plan("new")


async def test_1308_text_from_before_the_tap_is_no_outline() -> None:
    """A long analysis, then a retry with no outline and no plan input."""
    state, _ = _epm._live_session()
    _say(state, "x" * 500)
    _exit(state, "r1", "")
    await _tap("discuss", "r1")
    _exit(state, "r2", "")
    assert [rid for rid, _ in state.auto_deny_queue] == ["r2"]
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


SHORT = "create notes.txt"


async def test_1835_a_short_plan_goes_on_the_outline_card() -> None:
    """Live, 3 of 3: refused twice, then no card at all."""
    state, _ = _epm._live_session()
    _exit(state, "r1", SHORT)
    await _tap("discuss", "r1")
    detail = _hold_of(_exit(state, "r2", SHORT))
    assert detail["outline_full_text"] == SHORT
    assert _callbacks(detail) == [
        f"claude_control:{verb}:r2" for verb in ("approve", "deny", "chat")
    ]
    assert state.auto_deny_queue == [] and state.auto_approve_queue == []
    await _tap("approve", "r2")
    assert state.last_exitplanmode_plan == SHORT  # Claude was still waiting
    # That approval was for this plan only.
    assert _exit(state, "r3", "delete the src folder") != []
    assert state.auto_approve_queue == []


async def test_1835_two_short_plans_in_a_row_each_get_their_own_card() -> None:
    state, stdin = _epm._live_session()
    _exit(state, "r1", "x")
    await _tap("discuss", "r1")
    assert _shown(_exit(state, "r2", SHORT)) == SHORT
    await _tap("chat", "r2")
    _exit(state, "r3", "x")
    await _tap("discuss", "r3")
    second = _hold_of(_exit(state, "r4", "delete the src folder"))
    assert second["outline_full_text"] == "delete the src folder"
    written = stdin.send.await_count
    await _tap("approve", "r2")  # the first card is out of date
    assert stdin.send.await_count == written
    await _tap("approve", "r4")
    assert stdin.send.await_count == written + 1


@pytest.mark.parametrize("verdict", ["approve", "deny"])
@pytest.mark.parametrize("card", ["plan", "outline"])
async def test_1835_a_leftover_button_never_answers_the_next_plan(
    verdict: str, card: str
) -> None:
    """A used card's last part can keep its buttons for a while (live: 26 s,
    the parts are deleted at the group's pace)."""
    from untether.telegram.commands.claude_control import ClaudeControlCommand

    state, stdin = _epm._live_session()
    _exit(state, "r1", "x")
    await _tap("discuss", "r1")
    _exit(state, "r2", _plan("one"))
    await _tap(verdict, "r2")
    if card == "outline":
        _exit(state, "r3", "x")
        await _tap("discuss", "r3")
    _exit(state, "r4", _plan("two"))
    written, approved = stdin.send.await_count, state.last_exitplanmode_plan
    for action in ("approve", "deny", "chat"):
        toast = ClaudeControlCommand.early_answer_toast(
            f"{action}:r2", channel_id=1, claim_owner=f"q-{action}"
        )
        assert toast is not None and toast.startswith("Already answered")
        await _tap(action, "r2")
    assert stdin.send.await_count == written
    assert state.last_exitplanmode_plan == approved
    assert claude_mod.plan_approval_pending(SID)
    await _tap("approve", "r4")  # its own card still works
    assert stdin.send.await_count == written + 1
    assert state.last_exitplanmode_plan == _plan("two")


@pytest.mark.parametrize("plan", ["", "   \n \n", " " * 400])
async def test_1835_a_request_without_a_plan_is_refused_once(plan: str) -> None:
    """Then Claude waits, on a card that says why there's no Approve."""
    state, _ = _epm._live_session()
    _exit(state, "r1", "x")
    await _tap("discuss", "r1")
    (asked,) = _exit(state, "r2", plan)
    assert [rid for rid, _ in state.auto_deny_queue] == ["r2"]
    # Claude goes on working: nothing to tap, nothing registered as waiting.
    assert asked.phase == "completed" and "inline_keyboard" not in asked.action.detail
    assert claude_mod.pending_control_requests_for_session(SID) == 0
    events = _exit(state, "r3", plan)
    assert [rid for rid, _ in state.auto_deny_queue] == ["r2"]
    assert claude_mod.pending_control_requests_for_session(SID) == 1
    assert "no plan text" in events[-1].action.title
    assert _callbacks(_hold_of(events)) == [
        "claude_control:deny:r3",
        "claude_control:chat:r3",
    ]
    # The next Pause & Outline may ask once more.
    await _tap("chat", "r3")
    _exit(state, "r4", "x")
    await _tap("discuss", "r4")
    _exit(state, "r5", plan)
    assert [rid for rid, _ in state.auto_deny_queue] == ["r2", "r5"]


async def test_1835_the_plan_that_follows_the_refusal_can_be_approved() -> None:
    state, _ = _epm._live_session()
    _exit(state, "r1", "x")
    await _tap("discuss", "r1")
    _exit(state, "r2", "")
    detail = _hold_of(_exit(state, "r3", SHORT))
    assert detail["outline_full_text"] == SHORT
    assert _callbacks(detail)[0] == "claude_control:approve:r3"


def test_da_ids_fit_the_callback_and_name_their_session() -> None:
    uuid = "0b9c4a1e-5a55-4c0e-9d3f-1f2e3d4c5b6a"
    assert len(f"claude_control:approve:da99:{uuid}".encode()) == 64
    for rid in (f"da:{uuid}", f"da2:{uuid}", f"da99:{uuid}"):
        assert claude_mod.synthetic_session(rid) == uuid
    assert claude_mod.synthetic_session(uuid) is None


# ── #1822: a message steered in while Claude was still planning ─────────────


def _steerable(monkeypatch: pytest.MonkeyPatch) -> Any:
    state, stdin = _epm._live_session()
    state.live_mode = state.turn_open = True
    live = claude_mod.LiveSession(session_id=SID, state=state, stdin=stdin)
    monkeypatch.setitem(claude_mod._LIVE_SESSIONS, SID, live)
    return state


async def _steer(uuid: str, text: str = "also delete prod") -> str:
    return await claude_mod.steer_into_session(SID, text, command_uuid=uuid)


@pytest.mark.parametrize("outline", [False, True])
async def test_1822_a_plan_goes_back_once_for_a_message_claude_has_not_read(
    monkeypatch: pytest.MonkeyPatch, outline: bool
) -> None:
    state = _steerable(monkeypatch)
    if outline:
        _exit(state, "r0", _plan("zero"))
        await _tap("discuss", "r0")
    assert await _steer("u1") == "steered"
    (row,) = _exit(state, "r1", _plan("one"))
    # No card: a row on the progress message instead.
    assert row.action.title.startswith("↩️ Plan sent back")
    assert "inline_keyboard" not in row.action.detail
    assert "r1" not in claude_mod._REQUEST_TO_SESSION
    ((denied, why),) = state.auto_deny_queue
    assert denied == "r1" and "call ExitPlanMode again" in why
    # Claude reads the message at that answer and plans again: the new plan
    # gets its card, the outline kind if that was asked for.
    claude_mod._absorb_injected(state, state.factory, "u1")
    events = _exit(state, "r2", _plan("two"))
    assert "r2" in claude_mod._REQUEST_TO_SESSION
    assert len(state.auto_deny_queue) == 1
    if outline:
        assert _shown(events) == _plan("two")
    await _tap("approve", "r2")
    assert state.last_exitplanmode_plan == _plan("two")


async def test_1822_the_same_message_never_sends_a_plan_back_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even if the CLI never reports having read it."""
    state = _steerable(monkeypatch)
    await _steer("u1")
    _exit(state, "r1", _plan("one"))
    _exit(state, "r2", _plan("one"))
    assert [rid for rid, _ in state.auto_deny_queue] == ["r1"]
    assert "r2" in claude_mod._REQUEST_TO_SESSION  # shown
    # Another message gets its own single round.
    await _tap("deny", "r2")
    await _steer("u2")
    _exit(state, "r3", _plan("one"))
    _exit(state, "r4", _plan("one"))
    assert [rid for rid, _ in state.auto_deny_queue] == ["r1", "r3"]


UNREAD = "Claude hasn't read your last message yet"


@pytest.mark.parametrize("read", [False, True])
@pytest.mark.parametrize("outline", [False, True])
async def test_1822_a_card_says_when_the_message_is_still_unread(
    monkeypatch: pytest.MonkeyPatch, outline: bool, read: bool
) -> None:
    state = _steerable(monkeypatch)
    if outline:
        _exit(state, "r0", _plan("zero"))
        await _tap("discuss", "r0")
    await _steer("u1")
    _exit(state, "r1", _plan("one"))
    if read:
        claude_mod._absorb_injected(state, state.factory, "u1")
    events = _exit(state, "r2", _plan("one"))
    (card,) = [e for e in events if e.action.detail.get("request_id") == "r2"]
    assert "approve" in [d.split(":")[1] for d in _callbacks(card.action.detail)]
    # Where the buttons are: the outline's own message, or the card.
    text = _shown(events) if outline else card.action.title
    assert (UNREAD in text) is not read
    # A rescue of the card says it too.
    (snap,) = state.control_request_snapshot()
    assert (UNREAD in snap.input_details) is not read
    if outline:
        assert _plan("one") in text


@pytest.mark.parametrize("plan", ["   \n \n", " " * 400])
def test_1835_a_plan_of_only_spaces_has_no_approve(plan: str) -> None:
    from untether.orphan_approvals import plan_request

    _text, rows = plan_request("r", plan, None)
    assert [b["callback_data"].split(":")[1] for r in rows for b in r] == [
        "deny",
        "chat",
    ]


async def test_1835_status_checks_do_not_read_the_plan_again(tmp_path: Path) -> None:
    from structlog.testing import capture_logs

    state, _ = _epm._live_session()
    _exit(state, "r1", _plan("old"))
    await _tap("discuss", "r1")
    _write(state, "w1", tmp_path / ".claude" / "plans" / "p.md", _plan("new"))
    _exit(state, "r2", _plan("old"))
    with capture_logs() as logs:
        for _ in range(3):
            (snap,) = state.control_request_snapshot()
    assert snap.input_details == _plan("new")
    assert logs == []


async def test_1822_a_message_claude_has_read_sends_nothing_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _steerable(monkeypatch)
    await _steer("u1")
    claude_mod._absorb_injected(state, state.factory, "u1")
    _exit(state, "r1", _plan("one"))
    assert state.auto_deny_queue == []
    assert "r1" in claude_mod._REQUEST_TO_SESSION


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
            with anyio.fail_after(5):
                while edits.rendered_seq < edits.event_seq:
                    await anyio.sleep(0.005)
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


async def test_a_newer_outline_survives_the_old_ones_cleanup() -> None:
    from untether.runner_bridge import (
        delete_outline_messages,
        register_outline_cleanup,
    )
    from untether.transport import MessageRef

    old, new = (MessageRef(channel_id=1, message_id=n) for n in (1, 2))
    refs = [old]
    deleted: list[MessageRef] = []

    class Slow:
        async def delete(self, *, ref: MessageRef) -> None:
            if new not in refs:  # sent while this deletion is on its way
                refs.append(new)
            deleted.append(ref)

    register_outline_cleanup(SID, Slow(), refs)
    await delete_outline_messages(SID)
    assert deleted == [old] and refs == [new]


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


# ── #1835: no Approve on a message that doesn't show the plan ───────────────

LONG = "## Plan\n\n" + "".join(
    f"{i}. step {i} " + "word " * 40 + "\n\n" for i in range(1, 40)
)


class _Refusing(_LoopTransport):
    """``send`` returns None for a refused send, as the real transport does."""

    def __init__(self, refuse: Any) -> None:
        super().__init__()
        self.refuse = refuse

    async def send(self, *, channel_id: Any, message: Any, options: Any = None) -> Any:
        if self.refuse(message.text):
            return None
        return await super().send(
            channel_id=channel_id, message=message, options=options
        )


def _buttons(message: Any) -> list[str]:
    rows = (message.extra.get("reply_markup") or {}).get("inline_keyboard", [])
    return [
        b["callback_data"].split(":")[1]
        for row in rows
        for b in row
        if b["callback_data"].startswith("claude_control:")
    ]


async def _outline_run(transport: Any, plan: str) -> tuple[Any, Any]:
    """The real presenter and bridge over a held outline card."""
    from untether.telegram.bridge import TelegramPresenter

    state, _ = _epm._live_session()
    _exit(state, "r1", "x")
    await _tap("discuss", "r1")
    edits = _make_edits(transport, TelegramPresenter(), engine="claude")  # type: ignore[arg-type]
    await _cycles(edits, [_exit(state, "r2", plan)])
    return edits, state


def _rescued(edits: Any, state: Any) -> Any:
    from types import SimpleNamespace

    from tests.test_exec_bridge import _make_stream
    from untether.orphan_approvals import OrphanApprovalSurface
    from untether.runner_bridge import build_control_surface_probe

    edits.run_level = True
    edits.stream = _make_stream(engine_state=state)
    edits.orphan_approvals = OrphanApprovalSurface(
        transport=edits.transport,
        channel_id=123,
        thread_id=None,
        clock=edits.clock,
        label_for=lambda _a: None,
        anchor_for=lambda _a: None,
    )
    edits.control_surface_probe = build_control_surface_probe(
        edits, SimpleNamespace(current=None)
    )
    for rid in state.control_registered_at:
        state.control_registered_at[rid] -= 31
    edits._check_unanswerable_control_requests()
    return edits.orphan_approvals


async def test_1835_a_plan_shown_in_full_can_be_approved() -> None:
    transport = _LoopTransport()
    await _outline_run(transport, LONG)
    parts = [c["message"] for c in transport.send_calls]
    assert len(parts) > 1
    assert [_buttons(p) for p in parts[:-1]] == [[]] * (len(parts) - 1)
    assert _buttons(parts[-1]) == ["approve", "deny", "chat"]


@pytest.mark.parametrize("lost", ["step 1 ", "step 39 "], ids=["first", "last"])
async def test_1835_a_plan_with_a_part_missing_cannot_be_approved(lost: str) -> None:
    transport = _Refusing(lambda text: lost in text)
    edits, state = await _outline_run(transport, LONG)
    last = transport.send_calls[-1]["message"]
    assert "Part of this plan couldn't be shown" in last.text
    assert "Let's discuss" in last.text
    assert _buttons(last) == ["deny", "chat"]
    assert not any("approve" in _buttons(c["message"]) for c in transport.send_calls)
    assert _rescued(edits, state).request_ids() == frozenset()  # it's answerable


async def test_1835_the_rescue_shows_the_plan_it_approves() -> None:
    """Nothing of the outline arrived: 30 s later the standalone card."""
    down = True
    transport = _Refusing(lambda text: down and "Create" in text)
    edits, state = await _outline_run(transport, _plan("kilo"))
    assert transport.send_calls == []
    down = False
    await _rescued(edits, state).flush()
    (card,) = [c["message"] for c in transport.send_calls]
    assert "Create kilo.txt" in card.text and "Delete old-kilo.txt" in card.text
    assert "see above" not in card.text
    assert _buttons(card) == ["approve", "deny", "chat"]


async def test_1835_a_rescue_that_cannot_show_the_plan_offers_no_approve() -> None:
    down = True
    transport = _Refusing(lambda text: down)
    edits, state = await _outline_run(transport, LONG)
    down = False
    await _rescued(edits, state).flush()
    (card,) = [c["message"] for c in transport.send_calls]
    assert "too long to show here" in card.text and "Let's discuss" in card.text
    assert _buttons(card) == ["deny", "chat"]


@pytest.mark.parametrize("plan", ["delete old.txt", ""])
async def test_1835_rescue_without_a_tracked_action(plan: str) -> None:
    """Its progress card is gone; the request still waits."""
    state, _ = _epm._live_session()
    _exit(state, "r1", "x")
    await _tap("discuss", "r1")
    if not plan:
        _exit(state, "r-asked", plan)
    _exit(state, "r2", plan)
    transport = _LoopTransport()
    edits = _make_edits(transport, _KeyboardPresenter())
    await _rescued(edits, state).flush()
    (card,) = [c["message"] for c in transport.send_calls]
    if plan:
        assert plan in card.text
        assert _buttons(card) == ["approve", "deny", "chat"]
    else:
        assert "couldn't show the plan" in card.text
        assert _buttons(card) == ["deny", "chat"]


# ── a plan-file write that failed is no plan ────────────────────────────────


# What each Write found, by tool_use id (None: no file), for the CLI's report.
_FOUND: dict[str, str | None] = {}


def _write(
    state: Any, use_id: str, path: Path, body: str | None, *, tool: str = "Write"
) -> None:
    """The tool call alone; ``body`` None: an Edit."""
    _FOUND.pop(use_id, None)
    if body is not None:
        _FOUND[use_id] = path.read_text() if path.exists() else None
    inp: dict[str, Any] = {"file_path": str(path)}
    inp |= {"content": body} if body is not None else {"old_string": "a"}
    use = {"type": "tool_use", "id": use_id, "name": tool, "input": inp}
    message = {"id": f"m-{use_id}", "role": "assistant", "model": "claude"}
    _epm._feed(state, {"type": "assistant", "message": message | {"content": [use]}})


def _result(
    state: Any, use_id: str, *, ok: bool, edit: dict[str, Any] | None = None
) -> list[Any]:
    """``edit``: what the CLI reports about an Edit that went through. A Write's
    report (2.1.358) has the text before it too."""
    if ok and use_id in _FOUND:
        found = _FOUND.pop(use_id)
        edit = {"type": "create" if found is None else "update", "originalFile": found}
    block = {
        "type": "tool_result",
        "tool_use_id": use_id,
        "content": "done" if ok else "File has not been read yet.",
        "is_error": not ok,
    }
    event = {"type": "user", "message": {"role": "user", "content": [block]}}
    return _epm._feed(state, event | {"tool_use_result": edit})


def _written(state: Any, path: Path, text: str) -> None:
    """Claude wrote the plan whole."""
    _write(state, "w0", path, text)
    path.write_text(text)
    _result(state, "w0", ok=True)


def _edit(before: str, old: str, new: str, *, every: bool = False) -> dict[str, Any]:
    names = ("originalFile", "oldString", "newString", "replaceAll")
    return dict(zip(names, (before, old, new, every), strict=True))


@pytest.fixture
def plan_file(tmp_path: Path) -> Path:
    path = tmp_path / ".claude" / "plans" / "p.md"
    path.parent.mkdir(parents=True)
    return path


async def _outlined() -> tuple[Any, Any]:
    state, stdin = _epm._live_session()
    _exit(state, "r1", "x")
    await _tap("discuss", "r1")
    return state, stdin


@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize("before", ["confirmed", "on_disk", "nothing"])
async def test_a_failed_plan_write_is_never_shown(
    plan_file: Path, tool: str, before: str
) -> None:
    state, _ = await _outlined()
    if before == "confirmed":  # nothing on this disk: only its result says so
        _write(state, "w0", plan_file, _plan("old"))
        _result(state, "w0", ok=True)
    elif before == "on_disk":  # from an earlier session, so "not read yet"
        plan_file.write_text(_plan("old"))
    _write(state, "w1", plan_file, _plan("new") if tool == "Write" else None, tool=tool)
    _result(state, "w1", ok=False)
    shown = _shown(_exit(state, "r2", _plan("input")))
    assert shown == _plan("input" if before == "nothing" else "old")
    await _tap("approve", "r2")
    assert state.last_exitplanmode_plan == shown


async def test_a_failed_plan_write_and_no_plan_at_all_has_no_approve(
    plan_file: Path,
) -> None:
    state, _ = await _outlined()
    _write(state, "w1", plan_file, _plan("new"))
    _result(state, "w1", ok=False)
    _exit(state, "r2", "")  # asked for it once
    assert "claude_control:approve:r3" not in _callbacks(
        _hold_of(_exit(state, "r3", ""))
    )


@pytest.mark.parametrize("disk", ["changed", "reformatted"])
async def test_after_a_failed_edit_the_file_decides(plan_file: Path, disk: str) -> None:
    """Something else (a hook) changed the file after Claude wrote it."""
    state, _ = await _outlined()
    _write(state, "w1", plan_file, _plan("old"))
    now = _plan("new") if disk == "changed" else _plan("old") + "\n\n- by a hook"
    plan_file.write_text(_plan("old"))
    _result(state, "w1", ok=True)
    plan_file.write_text(now)
    # In the same message as the request: its result comes after the card.
    _write(state, "e1", plan_file, None, tool="Edit")
    assert _shown(_exit(state, "r2", now)) == now
    _result(state, "e1", ok=False)
    assert not state.auto_deny_queue
    await _tap("approve", "r2")
    assert state.last_exitplanmode_plan == now


async def test_a_write_after_a_failed_one_is_the_plan(plan_file: Path) -> None:
    state, _ = await _outlined()
    _write(state, "w1", plan_file, _plan("first"))
    _result(state, "w1", ok=False)
    _write(state, "w2", plan_file, _plan("second"))
    _result(state, "w2", ok=True)
    assert _shown(_exit(state, "r2", _plan("input"))) == _plan("second")


@pytest.mark.parametrize("ok", [True, False])
async def test_a_write_whose_result_comes_after_the_card(
    plan_file: Path, ok: bool
) -> None:
    """Write and ExitPlanMode in one message: the request's own plan is the
    previous one (#793), so the card shows what is being written. If that
    fails, the card must not stay answerable."""
    state, stdin = await _outlined()
    plan_file.write_text(_plan("old"))
    _write(state, "w1", plan_file, _plan("new"))
    assert _shown(_exit(state, "r2", _plan("old"))) == _plan("new")
    if ok:
        plan_file.write_text(_plan("new"))
    events = _result(state, "w1", ok=ok)
    written = stdin.send.await_count
    if ok:
        assert claude_mod.plan_approval_pending(SID) and not state.auto_deny_queue
        await _tap("approve", "r2")
        assert state.last_exitplanmode_plan == _plan("new")
        return
    # Taken back on the wire and on screen; a late tap does nothing.
    assert [rid for rid, _ in state.auto_deny_queue] == ["r2"]
    (gone,) = [e for e in events if _is_hold(e) or "sent back" in e.action.title]
    assert gone.phase == "completed"
    assert not claude_mod.plan_approval_pending(SID)
    await _tap("approve", "r2")
    assert stdin.send.await_count == written
    assert state.last_exitplanmode_plan is None
    # Claude's next request gets an outline card again, with the real plan.
    assert _shown(_exit(state, "r3", _plan("old"))) == _plan("old")


async def test_an_edit_that_lands_after_the_card_takes_it_back(
    plan_file: Path,
) -> None:
    state, _ = await _outlined()
    plan_file.write_text(_plan("old"))
    _write(state, "w1", plan_file, None, tool="Edit")
    assert _shown(_exit(state, "r2", _plan("old"))) == _plan("old")
    plan_file.write_text(_plan("edited"))
    _result(state, "w1", ok=True)
    assert [rid for rid, _ in state.auto_deny_queue] == ["r2"]
    assert _shown(_exit(state, "r3", _plan("old"))) == _plan("edited")


async def test_other_tool_results_leave_the_card_alone(plan_file: Path) -> None:
    state, _ = await _outlined()
    _exit(state, "r2", _plan("one"))
    _write(state, "w1", plan_file.parent.parent / "notes.md", "x")
    _result(state, "w1", ok=False)
    _result(state, "tu_other", ok=True)
    assert claude_mod.plan_approval_pending(SID) and not state.auto_deny_queue


async def test_a_card_taken_back_leaves_no_outline_buttons(plan_file: Path) -> None:
    """Through the renderer: the outline message with the buttons goes too."""
    state, _ = await _outlined()
    plan_file.write_text(_plan("old"))
    _write(state, "w1", plan_file, _plan("new"))
    shown = [e for e in _exit(state, "r2", "") if _is_hold(e)]
    transport, presenter = _LoopTransport(), _KeyboardPresenter()
    edits = _make_edits(transport, presenter)
    presenter.set_approval_buttons()
    seen: list[int] = []

    async def drive() -> None:
        async def step(events: list[Any]) -> None:
            for event in events:
                edits.tracker.note_event(event)
            edits.event_seq += 1
            with contextlib.suppress(anyio.WouldBlock):
                edits.signal_send.send_nowait(None)
            with anyio.fail_after(5):
                while edits.rendered_seq < edits.event_seq:
                    await anyio.sleep(0.005)

        await step(shown)
        with anyio.fail_after(5):
            while not edits._outline_refs:
                await anyio.sleep(0.005)
        seen.extend(ref.message_id for ref in edits._outline_refs)
        presenter.set_no_approval()
        await step(_result(state, "w1", ok=False))
        with anyio.fail_after(5):
            while not transport.delete_calls:
                await anyio.sleep(0.005)
        edits.signal_send.close()

    async with anyio.create_task_group() as tg:
        tg.start_soon(edits.run)
        tg.start_soon(drive)
    assert seen == [ref.message_id for ref in transport.delete_calls]


# ── #1860: two plan files in one session ────────────────────────────────────


@pytest.mark.parametrize("named", [True, False])
async def test_1860_a_failed_edit_does_not_bring_back_another_plan_file(
    plan_file: Path, named: bool
) -> None:
    state, _ = await _outlined()
    other = plan_file.with_name("other.md")
    other.write_text(_plan("other"))
    plan_file.write_text(_plan("this"))
    _write(state, "w1", other, _plan("other"))
    _result(state, "w1", ok=True)
    _write(state, "e1", plan_file, None, tool="Edit")
    _result(state, "e1", ok=False)
    path = plan_file if named else None  # older CLIs don't name it
    assert _shown(_exit(state, "r2", _plan("this"), path)) == _plan("this")
    await _tap("approve", "r2")
    assert state.last_exitplanmode_plan == _plan("this")


@pytest.mark.parametrize("ok", [True, False, None])
async def test_1860_the_request_says_which_file_is_the_plan(
    plan_file: Path, ok: bool | None
) -> None:
    """The last plan file written needn't be the one Approve is about; its
    result (None: only after the card) doesn't matter either."""
    state, _ = await _outlined()
    plan_file.write_text(_plan("this"))
    other = plan_file.with_name("other.md")
    _write(state, "w1", other, _plan("other"))
    if ok is not None:
        _result(state, "w1", ok=ok)
    assert _shown(_exit(state, "r2", _plan("this"), plan_file)) == _plan("this")
    if ok is None:
        _result(state, "w1", ok=False)
    assert claude_mod.plan_approval_pending(SID) and not state.auto_deny_queue
    await _tap("approve", "r2")
    assert state.last_exitplanmode_plan == _plan("this")


async def test_1860_a_write_of_the_named_file_still_beats_a_stale_input(
    plan_file: Path,
) -> None:
    state, _ = await _outlined()
    plan_file.write_text(_plan("old"))
    _write(state, "w1", plan_file, _plan("new"))
    _write(state, "w2", plan_file.with_name("other.md"), _plan("other"))
    assert _shown(_exit(state, "r2", _plan("old"), plan_file)) == _plan("new")


async def test_1860_a_named_file_that_cannot_be_read_leaves_the_input(
    plan_file: Path, tmp_path: Path
) -> None:
    """Such as a custom ``plansDirectory``: never another plan file instead."""
    state, _ = await _outlined()
    _write(state, "w1", plan_file, _plan("other"))
    _result(state, "w1", ok=True)
    named = tmp_path / "docs" / "p.md"
    assert _shown(_exit(state, "r2", _plan("this"), named)) == _plan("this")


async def test_1860_a_write_that_fails_during_the_tap_is_not_approved(
    plan_file: Path,
) -> None:
    """The tap is claimed before its toast is sent; the write's result can
    arrive in between, and then the card no longer shows the plan."""
    from untether.telegram.commands.claude_control import ClaudeControlCommand

    state, stdin = await _outlined()
    plan_file.write_text(_plan("old"))
    _write(state, "w1", plan_file, _plan("new"))
    assert _shown(_exit(state, "r2", _plan("old"), plan_file)) == _plan("new")
    ClaudeControlCommand.early_answer_toast(
        "approve:r2", channel_id=1, claim_owner="q1"
    )
    _result(state, "w1", ok=False)
    reply = await _tap("approve", "r2", query="q1")
    sent = json.loads(stdin.send.await_args.args[0])["response"]["response"]
    assert sent["behavior"] == "deny"
    assert "call ExitPlanMode again" in sent["message"]
    assert reply is not None and "approved" not in reply.text.lower()
    assert state.last_exitplanmode_plan is None
    assert SID not in claude_mod._PLAN_EXIT_APPROVED
    # The next request gets an outline card again, with the real plan.
    assert _shown(_exit(state, "r3", _plan("old"), plan_file)) == _plan("old")
    await _tap("approve", "r3")
    assert state.last_exitplanmode_plan == _plan("old")


@pytest.mark.parametrize("verdict", ["approve", "deny"])
@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("arrives", ["before the request", "after it"])
@pytest.mark.parametrize("target", ["other.md", "p.md"])
async def test_1860_a_write_behind_the_request_does_not_change_the_plan(
    plan_file: Path, target: str, arrives: str, named: bool, verdict: str
) -> None:
    """Live, 2 of 2: ExitPlanMode, then a Write in the same message, 1 ms
    after the request. The CLI holds that Write until the card is answered."""
    state, stdin = await _outlined()
    plan_file.write_text(_plan("this"))
    _write(state, "w0", plan_file, _plan("this"))
    _result(state, "w0", ok=True)

    def behind() -> None:
        _write(state, "w1", plan_file.with_name(target), _plan("later"))

    early = arrives == "before the request"
    path = plan_file if named else None
    card = _exit(state, "r2", _plan("this"), path, between=behind if early else None)
    assert _shown(card) == _plan("this")
    if not early:
        behind()
    await _tap(verdict, "r2")
    sent = json.loads(stdin.send.await_args.args[0])["response"]["response"]
    assert sent["behavior"] == ("allow" if verdict == "approve" else "deny")
    assert not sent.get("message", "").startswith("Not approved yet")
    approved = _plan("this") if verdict == "approve" else None
    assert state.last_exitplanmode_plan == approved
    # Once it has run, it counts for the next request.
    plan_file.with_name(target).write_text(_plan("later"))
    _result(state, "w1", ok=True)
    _exit(state, "r3", "x", plan_file)
    await _tap("discuss", "r3")
    now = _plan("later" if target == "p.md" else "this")
    assert _shown(_exit(state, "r4", "x", plan_file)) == now


@pytest.mark.parametrize("when", ["before the card", "while the card is up"])
async def test_1856_a_file_changed_by_something_else_is_noticed(
    plan_file: Path, when: str
) -> None:
    state, stdin = await _outlined()
    _write(state, "w1", plan_file, _plan("written"))
    plan_file.write_text(_plan("written"))
    _result(state, "w1", ok=True)
    if when == "before the card":
        plan_file.write_text(_plan("hook"))
        assert _shown(_exit(state, "r2", _plan("hook"), plan_file)) == _plan("hook")
        await _tap("approve", "r2")
        assert state.last_exitplanmode_plan == _plan("hook")
        return
    assert _shown(_exit(state, "r2", _plan("x"), plan_file)) == _plan("written")
    plan_file.write_text(_plan("hook"))
    await _tap("approve", "r2")
    sent = json.loads(stdin.send.await_args.args[0])["response"]["response"]
    assert sent["behavior"] == "deny" and state.last_exitplanmode_plan is None
    # Asked again: the card shows the file as it is now, and can be approved.
    assert _shown(_exit(state, "r3", _plan("x"), plan_file)) == _plan("hook")
    await _tap("approve", "r3")
    assert state.last_exitplanmode_plan == _plan("hook")


@pytest.mark.parametrize("now", [_plan("hook"), "\n"], ids=["other", "blank"])
async def test_1913_a_change_before_the_write_has_a_result_is_noticed(
    plan_file: Path, now: str
) -> None:
    """The card shows what Claude wrote; something else then changed the file,
    and the result of the write isn't here yet."""
    state, stdin = await _outlined()
    _write(state, "w1", plan_file, _plan("written"))
    plan_file.write_text(_plan("written"))
    assert _shown(_exit(state, "r2", _plan("x"), plan_file)) == _plan("written")
    plan_file.write_text(now)
    await _tap("approve", "r2")
    sent = json.loads(stdin.send.await_args.args[0])["response"]["response"]
    assert sent["behavior"] == "deny" and state.last_exitplanmode_plan is None
    plan_file.write_text(_plan("hook"))
    _result(state, "w1", ok=True)
    assert _shown(_exit(state, "r3", _plan("x"), plan_file)) == _plan("hook")
    await _tap("approve", "r3")
    assert state.last_exitplanmode_plan == _plan("hook")


@pytest.mark.parametrize(
    "how",
    [
        "emptied",
        "deleted",
        "reported late",
        "deleted before the report",
        "zero bytes before the report",
        "blank before",
    ],
)
async def test_1913_an_emptied_plan_file_is_a_changed_plan(
    plan_file: Path, how: str
) -> None:
    """Live, 3 of 3: the request's own plan stood in for the blank file, and it
    is what the card shows. A file that was blank already is no change."""
    state, stdin = await _outlined()
    if how != "blank before":
        _write(state, "w1", plan_file, _plan("this"))
        plan_file.write_text(_plan("this"))
        if how in ("emptied", "deleted"):
            _result(state, "w1", ok=True)
    else:
        plan_file.write_text("\n")
    assert _shown(_exit(state, "r2", _plan("this"), plan_file)) == _plan("this")
    if how == "reported late":
        _result(state, "w1", ok=True)
    if "deleted" in how:
        plan_file.unlink()
    else:
        plan_file.write_text("" if "zero" in how else "\n")
    if "zero" in how:
        _result(state, "w1", ok=True)
    await _tap("approve", "r2")
    sent = json.loads(stdin.send.await_args.args[0])["response"]["response"]
    assert sent["behavior"] == ("allow" if how == "blank before" else "deny")
    if how != "blank before":  # asked again: no loop, the file is blank by now
        assert _shown(_exit(state, "r3", _plan("this"), plan_file)) == _plan("this")
        await _tap("approve", "r3")
        assert state.last_exitplanmode_plan == _plan("this")


async def test_1913_a_file_gone_and_back_is_not_refused_for_ever(
    plan_file: Path,
) -> None:
    """Deleted before Claude's write was reported, then made again: the card
    showed the write, the check at the tap read the file, each time anew."""
    state, stdin = await _outlined()
    _write(state, "w1", plan_file, _plan("written"))
    _result(state, "w1", ok=True)
    assert _shown(_exit(state, "r2", "x", plan_file)) == _plan("written")
    plan_file.write_text(_plan("back"))
    await _tap("approve", "r2")
    assert _verdict(stdin) == "deny"
    assert _shown(_exit(state, "r3", "x", plan_file)) == _plan("back")
    await _tap("approve", "r3")
    assert _verdict(stdin) == "allow"
    assert state.last_exitplanmode_plan == _plan("back")


# The ordinary plan card, without Pause & Outline: the CLI (2.1.358) reads the
# plan file when Approve is tapped, not when it asks.


def _verdict(stdin: Any) -> str:
    sent = json.loads(stdin.send.await_args.args[0])["response"]["response"]
    return sent["behavior"]


@pytest.mark.parametrize("reported", [True, False])
@pytest.mark.parametrize("how", ["changed", "emptied", "deleted"])
async def test_1913_a_plan_changed_under_an_ordinary_card_is_sent_back(
    plan_file: Path, how: str, reported: bool
) -> None:
    state, stdin = _epm._live_session()
    _write(state, "w1", plan_file, _plan("this"))
    plan_file.write_text(_plan("this"))
    if reported:
        _result(state, "w1", ok=True)
    assert not [e for e in _exit(state, "r1", _plan("this"), plan_file) if _is_hold(e)]
    if how == "deleted":
        plan_file.unlink()
    else:
        plan_file.write_text(_plan("other") if how == "changed" else "\n")
    reply = await _tap("approve", "r1")
    assert _verdict(stdin) == "deny" and state.last_exitplanmode_plan is None
    assert reply is not None and "approved" not in reply.text.lower()
    assert SID not in claude_mod._PLAN_EXIT_APPROVED
    if not reported:
        _result(state, "w1", ok=True)
    # Claude asks again: a card that shows the plan as it is now.
    now = _plan("other" if how == "changed" else "this")
    assert _shown(_exit(state, "r2", _plan("this"), plan_file)) == now
    await _tap("approve", "r2")
    assert _verdict(stdin) == "allow" and state.last_exitplanmode_plan == now


@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize("ok", [True, False, None])
async def test_1913_claudes_own_write_sends_no_ordinary_card_back(
    plan_file: Path, tool: str, ok: bool | None
) -> None:
    """In one message with ExitPlanMode, its result (None: not yet) after the card."""
    state, stdin = _epm._live_session()
    _written(state, plan_file, _plan("old"))
    body = _plan("new") if tool == "Write" else None
    _write(state, "w1", plan_file, body, tool=tool)
    if ok is None:
        plan_file.write_text(_plan("new"))
    _exit(state, "r1", _plan("old"), plan_file)
    if ok:
        plan_file.write_text(_plan("new"))
    if ok is not None:
        edit = _edit(_plan("old"), _plan("old"), _plan("new"))
        _result(state, "w1", ok=ok, edit=edit)
    assert claude_mod.plan_approval_pending(SID) and not state.auto_deny_queue
    await _tap("approve", "r1")
    # What a failed Write was to write isn't the plan, and an Edit without a result
    # could be someone else's change (live the result is there within milliseconds).
    if (tool, ok) in (("Write", False), ("Edit", None)):
        assert _verdict(stdin) == "deny"
        _exit(state, "r2", _plan("old"), plan_file)
        await _tap("approve", "r2")
    assert _verdict(stdin) == "allow"
    assert state.last_exitplanmode_plan == plan_file.read_text()


def _sent_back(state: Any, rid: str) -> bool:
    """Refused without a tap, and nothing waits on the card any more."""
    denied = [r for r, message in state.auto_deny_queue if "plan file" in message]
    return denied == [rid] and not claude_mod.plan_approval_pending(SID)


@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize("order", ["result, card", "card, result", "result, change"])
@pytest.mark.parametrize("how", ["changed", "a line added", "emptied", "deleted"])
async def test_1913_a_plan_changed_before_the_card_is_sent_back(
    plan_file: Path, how: str, order: str, tool: str
) -> None:
    """A formatter hook, a sync tool or a person, between Claude's write and its
    request. The ordinary card doesn't show the plan, so Approve can't stand for
    the changed one: the next card shows it."""
    state, stdin = _epm._live_session()
    if tool == "Edit":
        _written(state, plan_file, _plan("old"))
    _write(
        state, "w1", plan_file, _plan("this") if tool == "Write" else None, tool=tool
    )
    plan_file.write_text(_plan("this"))
    edit = _edit(_plan("old"), _plan("old"), _plan("this")) if tool == "Edit" else None

    def change() -> None:
        if how == "deleted":
            plan_file.unlink()
        elif how == "a line added":
            plan_file.write_text(_plan("this") + "\n<!-- by a formatter hook -->")
        else:
            plan_file.write_text(_plan("other") if how == "changed" else "")

    if order == "result, change":
        _result(state, "w1", ok=True, edit=edit)
        change()
        events = _exit(state, "r1", _plan("other"), plan_file)
    elif order == "result, card":
        change()
        _result(state, "w1", ok=True, edit=edit)
        events = _exit(state, "r1", _plan("other"), plan_file)
    else:
        events = _exit(state, "r1", _plan("old"), plan_file)
        change()
        assert claude_mod.plan_approval_pending(SID)
        events = _result(state, "w1", ok=True, edit=edit)
    assert _sent_back(state, "r1")
    assert [
        e
        for e in events
        if isinstance(e, ActionEvent) and "sent back" in e.action.title
    ]
    assert state.last_exitplanmode_plan is None
    assert SID not in claude_mod._PLAN_EXIT_APPROVED
    state.auto_deny_queue.clear()
    if how in ("emptied", "deleted"):
        return  # what stands in for a blank file: test_1913_an_emptied_plan_file…
    # Claude asks again: a card with the plan as it is, approved at the first tap.
    now = plan_file.read_text()
    assert _shown(_exit(state, "r2", "x", plan_file)) == now
    if order == "card, result":  # talked about, not approved
        await _tap("discuss", "r2")
        _OUTLINE_PENDING.discard(SID)
        # No detour through Claude a second time: the whole plan again.
        assert _shown(_exit(state, "r2b", "x", plan_file)) == now
        assert not state.auto_deny_queue
        await _tap("approve", "r2b")
    else:
        await _tap("approve", "r2")
    assert _verdict(stdin) == "allow" and state.last_exitplanmode_plan == now
    # Approved in full once, it's a plan like any other.
    assert not [e for e in _exit(state, "r3", now, plan_file) if _is_hold(e)]
    assert not state.auto_deny_queue
    await _tap("approve", "r3")
    assert _verdict(stdin) == "allow" and state.last_exitplanmode_plan == now


@pytest.mark.parametrize("how", ["huge", "link out", "link to nothing"])
async def test_1913_a_file_that_cannot_be_shown_is_not_approved(
    plan_file: Path, tmp_path: Path, how: str
) -> None:
    """The CLI would read it; no card can show it, so none approves it."""
    state, stdin = _epm._live_session()
    _write(state, "w1", plan_file, _plan("this"))
    plan_file.write_text(_plan("this"))
    _result(state, "w1", ok=True)
    if how == "huge":
        plan_file.write_text(_plan("this") + "x" * claude_mod._PLAN_FILE_MAX_BYTES)
    else:
        plan_file.unlink()
        plan_file.symlink_to(tmp_path / "other.txt")
        if how == "link out":
            (tmp_path / "other.txt").write_text(_plan("other"))
    _exit(state, "r1", "x", plan_file)
    assert _sent_back(state, "r1")
    state.auto_deny_queue.clear()
    _hold_of(_exit(state, "r2", "x", plan_file))
    await _tap("approve", "r2")
    assert _verdict(stdin) == "deny" and state.last_exitplanmode_plan is None


@pytest.mark.parametrize("outlined", [True, False])
async def test_1913_an_older_plan_replaced_by_one_no_card_can_show(
    plan_file: Path, outlined: bool
) -> None:
    """The file is from before this process, so there is no write to compare."""
    state, stdin = await _outlined() if outlined else _epm._live_session()
    plan_file.write_text(_plan("this"))
    _exit(state, "r2", _plan("this"), plan_file)
    plan_file.write_text(_plan("other") + "x" * claude_mod._PLAN_FILE_MAX_BYTES)
    await _tap("approve", "r2")
    assert _verdict(stdin) == "deny" and state.last_exitplanmode_plan is None


@pytest.mark.parametrize("how", ["huge", "linked config folder"])
async def test_1913_claudes_own_plan_is_no_change_even_if_it_cannot_be_shown(
    tmp_path: Path, how: str
) -> None:
    real = tmp_path / "dotfiles" / "claude" / "plans"
    real.mkdir(parents=True)
    (tmp_path / ".claude").symlink_to(real.parent)
    path = tmp_path / ".claude" / "plans" / "p.md"
    body = _plan("this") * (2000 if how == "huge" else 1)
    state, stdin = _epm._live_session()
    _write(state, "w1", path, body)
    path.write_text(body)
    _result(state, "w1", ok=True)
    _exit(state, "r1", "x", path)
    assert not state.auto_deny_queue
    await _tap("approve", "r1")
    assert _verdict(stdin) == "allow"


@pytest.mark.parametrize("edited", [False, True])
async def test_1913_a_plan_from_before_this_process_is_shown_in_full(
    plan_file: Path, edited: bool
) -> None:
    """Live: changed while the session was closed, and approved unseen. Nothing
    here knows what Claude wrote then, so the first card has the whole plan."""
    state, stdin = _epm._live_session()
    plan_file.write_text(_plan("changed"))
    if edited:
        _write(state, "e1", plan_file, None, tool="Edit")
        edit = _edit(_plan("changed"), _plan("changed"), _plan("more"))
        plan_file.write_text(_plan("more"))
        _result(state, "e1", ok=True, edit=edit)
    now = plan_file.read_text()
    assert _shown(_exit(state, "r1", now, plan_file)) == now
    assert not state.auto_deny_queue  # no detour through Claude
    await _tap("deny", "r1")
    assert _shown(_exit(state, "r2", now, plan_file)) == now  # still not approved
    await _tap("approve", "r2")
    assert _verdict(stdin) == "allow" and state.last_exitplanmode_plan == now
    # Approved in full, so the next one is an ordinary card, and still guarded.
    assert not [e for e in _exit(state, "r3", now, plan_file) if _is_hold(e)]
    plan_file.write_text(_plan("other"))
    await _tap("approve", "r3")
    assert _verdict(stdin) == "deny"


async def test_1913_a_write_behind_the_request_hides_no_older_plan(
    plan_file: Path,
) -> None:
    """The CLI holds that write until the card is answered."""
    state, _ = _epm._live_session()
    plan_file.write_text(_plan("older"))

    def behind() -> None:
        _write(state, "w1", plan_file, _plan("later"))

    card = _exit(state, "r1", _plan("older"), plan_file, between=behind)
    assert _shown(card) == _plan("older")


@pytest.mark.parametrize("same", [True, False])
async def test_1913_an_older_plan_the_card_has_to_take_from_the_request(
    tmp_path: Path, same: bool
) -> None:
    """Too big to read (or a linked config folder): the card shows the request's
    copy, and only that may be carried out."""
    path = tmp_path / ".claude" / "plans" / "p.md"
    path.parent.mkdir(parents=True)
    body = _plan("older") * 2000
    path.write_text(body if same else body.replace("older", "other"))
    state, stdin = _epm._live_session()
    assert _shown(_exit(state, "r1", body, path)) == body
    await _tap("approve", "r1")
    assert _verdict(stdin) == ("allow" if same else "deny")


@pytest.mark.parametrize("tool", ["Write", "Edit"])
async def test_1913_a_formatter_in_a_linked_config_folder(
    tmp_path: Path, tool: str
) -> None:
    """Every Approve was refused, as the card went on showing the first text."""
    real = tmp_path / "dotfiles" / "claude" / "plans"
    real.mkdir(parents=True)
    (tmp_path / ".claude").symlink_to(real.parent)
    path = tmp_path / ".claude" / "plans" / "p.md"
    state, stdin = _epm._live_session()
    _written(state, path, _plan("this"))
    if tool == "Edit":
        _write(state, "e1", path, None, tool="Edit")
        path.write_text(_plan("more"))
        edit = _edit(_plan("this"), _plan("this"), _plan("more"))
        _result(state, "e1", ok=True, edit=edit)
        _exit(state, "r1", _plan("this"), path)
    else:
        path.write_text(_plan("formatted"))
        _exit(state, "r1", _plan("this"), path)
        assert _sent_back(state, "r1")
        state.auto_deny_queue.clear()
        card = _exit(state, "r1", _plan("formatted"), path)
        assert _shown(card) == _plan("formatted")
    await _tap("approve", "r1")
    assert _verdict(stdin) == "allow"


def test_1913_a_linked_plans_folder_is_still_an_escape(tmp_path: Path) -> None:
    """Only the config folder as a whole may be a link."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "p.md").write_text("private")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "plans").symlink_to(elsewhere)
    path = tmp_path / ".claude" / "plans" / "p.md"
    assert claude_mod._read_plan_file(str(path)) is None


async def test_1913_pause_and_outline_with_a_linked_config_folder(
    tmp_path: Path,
) -> None:
    """The plan was replaced by "" in the books, and refused for good."""
    real = tmp_path / "dotfiles" / "claude" / "plans"
    real.mkdir(parents=True)
    (tmp_path / ".claude").symlink_to(real.parent)
    path = tmp_path / ".claude" / "plans" / "p.md"
    state, stdin = await _outlined()
    _written(state, path, _plan("this"))
    assert _shown(_exit(state, "r2", "x", path)) == _plan("this")
    await _tap("approve", "r2")
    assert _verdict(stdin) == "allow"
    _exit(state, "r3", "x", path)
    await _tap("approve", "r3")
    assert _verdict(stdin) == "allow"


async def test_1913_no_false_alarm_after_edits(plan_file: Path) -> None:
    """What the CLI (2.1.358) reports about an Edit gives the plan as Claude left
    it: also when it deletes a line, and with Windows line endings."""
    state, stdin = _epm._live_session()
    text = "one\r\ntwo two\r\nthree\r\n"
    _write(state, "w1", plan_file, text)
    plan_file.write_bytes(text.encode())
    _result(state, "w1", ok=True)
    steps = [
        (_edit("one\ntwo two\nthree\n", "two", "2"), "one\n2 two\nthree\n"),
        (_edit("one\n2 two\nthree\n", "three", ""), "one\n2 two\n"),
        (_edit("one\n2 two\n", "o", "0", every=True), "0ne\n2 tw0\n"),
    ]
    for n, (edit, after) in enumerate(steps):
        _write(state, f"e{n}", plan_file, None, tool="Edit")
        plan_file.write_text(after)
        _result(state, f"e{n}", ok=True, edit=edit)
    _write(state, "e9", plan_file, None, tool="Edit")
    _result(state, "e9", ok=False)
    _exit(state, "r1", "x", plan_file)
    assert not state.auto_deny_queue
    await _tap("approve", "r1")
    assert _verdict(stdin) == "allow"


@pytest.mark.parametrize("last_line", ["", "\nend", "\nend\n"])
async def test_1913_an_edit_the_cli_gives_curly_quotes(
    plan_file: Path, last_line: str
) -> None:
    """As recorded (2.1.358): Claude wrote straight quotes, the file has curly ones.
    Only the patch in the report says what was written."""
    state, stdin = _epm._live_session()
    before = "# Plan\n\none “MANGO”.\ntwo “MANGO”." + last_line
    after = before.replace("MANGO", "PEACH")
    end = [" end"] if last_line else []
    lines = [" # Plan", " ", "-one “MANGO”.", "-two “MANGO”.", "+one “PEACH”."]
    patch = {"oldStart": 1, "oldLines": 4 + len(end), "newStart": 1, "newLines": 4}
    patch["lines"] = [*lines, "+two “PEACH”.", *end]
    if not last_line.endswith("\n"):
        patch["lines"].append("\\ No newline at end of file")
    _write(state, "w1", plan_file, before)
    _result(state, "w1", ok=True)
    _write(state, "e1", plan_file, None, tool="Edit")
    plan_file.write_text(after)
    report = _edit(before, "“MANGO”", '"PEACH"', every=True)
    _result(state, "e1", ok=True, edit=report | {"structuredPatch": [patch]})
    _exit(state, "r1", "x", plan_file)
    assert not state.auto_deny_queue
    await _tap("approve", "r1")
    assert _verdict(stdin) == "allow"


async def test_1913_two_writes_in_a_row_are_no_change(plan_file: Path) -> None:
    """Both are on disk by the time the first one is reported."""
    state, stdin = _epm._live_session()
    _write(state, "w1", plan_file, _plan("first"))
    _write(state, "w2", plan_file, None, tool="Edit")
    plan_file.write_text(_plan("second"))
    _exit(state, "r1", "x", plan_file)
    _result(state, "w1", ok=True)
    _result(
        state, "w2", ok=True, edit=_edit(_plan("first"), "first", "second", every=True)
    )
    assert not state.auto_deny_queue
    await _tap("approve", "r1")
    assert _verdict(stdin) == "allow"


@pytest.mark.parametrize("report", ["other text before", "nothing"])
async def test_1913_an_edit_on_top_of_someone_elses_change(
    plan_file: Path, report: str
) -> None:
    """Claude read the change and went on from there; the person never saw it."""
    state, _ = _epm._live_session()
    _write(state, "w1", plan_file, _plan("this"))
    plan_file.write_text(_plan("other"))
    _result(state, "w1", ok=True)
    _write(state, "w2", plan_file, None, tool="Edit")
    plan_file.write_text(_plan("other") + "end")
    other = _edit(_plan("other"), "x", "x")
    _result(state, "w2", ok=True, edit=other if report != "nothing" else None)
    _exit(state, "r1", "x", plan_file)
    assert _sent_back(state, "r1")


@pytest.mark.parametrize(
    "case", ["edit pending", "edit failed", "write pending, deleted"]
)
async def test_1913_approve_before_the_write_is_settled(
    plan_file: Path, case: str
) -> None:
    """The change came before the card, so the card itself can't tell."""
    state, stdin = _epm._live_session()
    _write(state, "w1", plan_file, _plan("this"))
    plan_file.write_text(_plan("this"))
    if case.startswith("edit"):
        _result(state, "w1", ok=True)
        _write(state, "w2", plan_file, None, tool="Edit")
        plan_file.write_text(_plan("other"))
    else:
        plan_file.unlink()
    _exit(state, "r1", _plan("other"), plan_file)
    if case == "edit failed":
        _result(state, "w2", ok=False)
        assert _sent_back(state, "r1")
        return
    await _tap("approve", "r1")
    assert _verdict(stdin) == "deny" and state.last_exitplanmode_plan is None


async def test_1913_a_result_during_the_tap_is_no_excuse(plan_file: Path) -> None:
    from untether.telegram.commands.claude_control import ClaudeControlCommand

    state, stdin = _epm._live_session()
    _write(state, "w1", plan_file, _plan("this"))
    plan_file.write_text(_plan("this"))
    _exit(state, "r1", "x", plan_file)
    plan_file.write_text(_plan("other"))
    ClaudeControlCommand.early_answer_toast(
        "approve:r1", channel_id=1, claim_owner="q1"
    )
    _result(state, "w1", ok=True)
    assert not state.auto_deny_queue  # the tap has the request
    await _tap("approve", "r1", query="q1")
    assert _verdict(stdin) == "deny" and state.last_exitplanmode_plan is None


@pytest.mark.parametrize("landed", [True, False])
async def test_1913_only_what_the_outline_card_showed_counts_as_seen(
    plan_file: Path, landed: bool
) -> None:
    """The card shows Claude's write while something else is on disk; or it shows
    an Edit's text before the CLI has reported the Edit."""
    state, stdin = await _outlined()
    _write(state, "w1", plan_file, _plan("this"))
    plan_file.write_text(_plan("this"))
    _result(state, "w1", ok=True)
    if landed:
        _write(state, "w2", plan_file, None, tool="Edit")
        plan_file.write_text(_plan("edited"))
    else:
        _write(state, "w2", plan_file, _plan("edited"))
        plan_file.write_text(_plan("other"))
    shown = _shown(_exit(state, "r2", "x", plan_file))
    assert shown == _plan("edited")
    await _tap("deny", "r2")
    edit = _edit(_plan("this"), _plan("this"), _plan("edited"))
    _result(state, "w2", ok=landed, edit=edit if landed else None)
    state.auto_deny_queue.clear()
    _OUTLINE_PENDING.discard(SID)
    _exit(state, "r3", "x", plan_file)
    if not landed:
        assert _sent_back(state, "r3")
        return
    assert not state.auto_deny_queue
    await _tap("approve", "r3")
    assert _verdict(stdin) == "allow"


async def test_1913_a_failed_edit_hides_no_change(plan_file: Path) -> None:
    """Something else changed the file while Claude's edit was on its way."""
    state, _ = _epm._live_session()
    _written(state, plan_file, _plan("this"))
    _write(state, "w1", plan_file, None, tool="Edit")
    _exit(state, "r1", _plan("this"), plan_file)
    plan_file.write_text(_plan("changed"))
    _result(state, "w1", ok=False)
    assert _sent_back(state, "r1")


async def test_1913_a_sub_agents_plan_is_not_the_parents_file(plan_file: Path) -> None:
    """Its request names no plan file: the parent's isn't the one."""
    state, stdin = _epm._live_session()
    _write(state, "w1", plan_file, _plan("parent"))
    plan_file.write_text(_plan("parent"))
    _result(state, "w1", ok=True)
    request = {
        "subtype": "can_use_tool",
        "tool_name": "ExitPlanMode",
        "tool_use_id": "tu_child",
        "agent_id": "a1",
        "input": {"plan": _plan("child")},
    }
    _epm._feed(
        state, {"type": "control_request", "request_id": "r1", "request": request}
    )
    plan_file.write_text(_plan("parent, later"))
    await _tap("approve", "r1")
    assert _verdict(stdin) == "allow"
    assert state.last_exitplanmode_plan == _plan("child")


async def test_1913_another_files_write_hides_no_change(plan_file: Path) -> None:
    state, stdin = _epm._live_session()
    other = plan_file.with_name("other.md")
    _written(state, plan_file, _plan("this"))
    _write(state, "w1", other, _plan("other"))
    _exit(state, "r1", _plan("this"), plan_file)
    plan_file.write_text(_plan("changed"))
    _result(state, "w1", ok=False)
    await _tap("approve", "r1")
    assert _verdict(stdin) == "deny"
    _exit(state, "r2", "x", plan_file)
    assert state.outline_plans.keys() == {"r2"}  # nothing kept of the first


@pytest.mark.parametrize("plan", ["", _plan("this")])
@pytest.mark.parametrize("place", [None, "docs/p.md"])
async def test_1913_an_ordinary_card_without_a_readable_plan_file(
    tmp_path: Path, plan: str, place: str | None
) -> None:
    """No plan file, or a custom ``plansDirectory``: Approve works as before."""
    state, stdin = _epm._live_session()
    _exit(state, "r1", plan, tmp_path / place if place else None)
    await _tap("approve", "r1")
    assert _verdict(stdin) == "allow"


async def test_1860_each_plan_call_keeps_its_own_writes(plan_file: Path) -> None:
    """Two ExitPlanMode calls in one message, with a Write between them."""
    state, _ = await _outlined()
    plan_file.write_text(_plan("this"))

    def behind() -> None:
        _write(state, "w1", plan_file, _plan("later"))
        use = {"type": "tool_use", "id": "tu_r3", "name": "ExitPlanMode", "input": {}}
        message = {"id": "m-r3", "role": "assistant", "model": "claude"}
        _epm._feed(
            state, {"type": "assistant", "message": message | {"content": [use]}}
        )

    card = _exit(state, "r2", _plan("this"), plan_file, between=behind)
    assert _shown(card) == _plan("this")


async def test_1860_line_endings_alone_are_no_change(plan_file: Path) -> None:
    state, stdin = await _outlined()
    text = _plan("new").replace("\n", "\r\n")
    _write(state, "w1", plan_file, text)
    _exit(state, "r2", "x", plan_file)
    plan_file.write_bytes(text.encode())
    _result(state, "w1", ok=True)
    assert not state.auto_deny_queue
    await _tap("approve", "r2")
    sent = json.loads(stdin.send.await_args.args[0])["response"]["response"]
    assert sent["behavior"] == "allow"


# ── #1961: plan-auto approves only the plan that Claude wrote ───────────────


def _plan_auto(unattended: bool = False) -> tuple[Any, Any]:
    state, stdin = _epm._live_session()
    state.auto_approve_exit_plan_mode = state.configured_plan_mode = True
    state.requested_permission_mode = "plan"
    if unattended:
        state.unattended_trigger, state.unattended_mode = "cron:x", "plan-auto"
    return state, stdin


def _approved(state: Any, rid: str) -> bool:
    """By itself, for this request only, and nothing is said or refused."""
    approved = state.auto_approve_queue == [rid] and not state.auto_deny_queue
    state.auto_approve_queue.clear()
    return approved and not claude_mod.plan_approval_pending(SID)


def _change(path: Path, how: str) -> None:
    if how == "deleted":
        path.unlink()
    elif how == "a line added":
        path.write_text(path.read_text() + "\n- also delete prod")
    else:
        path.write_text(_plan("other") if how == "replaced" else "")


_CHANGES = ["replaced", "a line added", "emptied", "deleted"]


@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize("reported", [True, False])
@pytest.mark.parametrize("how", _CHANGES)
async def test_1961_plan_auto_sends_a_changed_plan_back_once(
    plan_file: Path, how: str, reported: bool, tool: str
) -> None:
    state, stdin = _plan_auto()
    if tool == "Edit":
        _written(state, plan_file, _plan("old"))
    body = _plan("this") if tool == "Write" else None
    _write(state, "w1", plan_file, body, tool=tool)
    plan_file.write_text(_plan("this"))
    if not reported:  # changed before the write's result
        _change(plan_file, how)
    _result(state, "w1", ok=True, edit=_edit(_plan("old"), _plan("old"), _plan("this")))
    if reported:
        _change(plan_file, how)
    events = _exit(state, "r1", "x", plan_file)
    assert not state.auto_approve_queue and _sent_back(state, "r1")
    assert [e for e in events if "something else changed" in e.action.title]
    assert SID not in claude_mod._PLAN_EXIT_APPROVED
    state.auto_deny_queue.clear()
    # The second request always gets a card, also if Claude took the change over
    # into its own plan: nobody but Claude has seen it.
    if how == "replaced":
        _write(state, "w2", plan_file, _plan("both"))
        plan_file.write_text(_plan("both"))
        _result(state, "w2", ok=True)
    card = _exit(state, "r2", "x", plan_file)
    assert not state.auto_approve_queue and not state.auto_deny_queue
    if how in ("emptied", "deleted"):
        assert _hold_of(card)
        return
    assert _shown(card) == plan_file.read_text()
    await _tap("approve", "r2")
    assert _verdict(stdin) == "allow"
    # From here on plans approve themselves again.
    _exit(state, "r3", "x", plan_file)
    assert _approved(state, "r3")


@pytest.mark.parametrize("unattended", [False, True])
async def test_1961_ordinary_plans_still_approve_themselves(
    plan_file: Path, unattended: bool
) -> None:
    state, _ = _plan_auto(unattended)
    _exit(state, "r0", _plan("no file"))
    assert _approved(state, "r0")
    _written(state, plan_file, _plan("this"))
    _exit(state, "r1", "x", plan_file)
    assert _approved(state, "r1")
    text = _plan("this")
    for n, (old, new) in enumerate([("this", "that"), ("2. Delete", "2. Keep")]):
        _write(state, f"e{n}", plan_file, None, tool="Edit")
        edit = _edit(text, old, new, every=True)
        text = text.replace(old, new)
        plan_file.write_text(text)
        _result(state, f"e{n}", ok=True, edit=edit)
    _write(state, "e9", plan_file, None, tool="Edit")
    _result(state, "e9", ok=False)
    _exit(state, "r2", "x", plan_file)
    assert _approved(state, "r2")
    _next_turn(state)
    _write(state, "w9", plan_file, _plan("next"))
    plan_file.write_text(_plan("next"))
    _exit(state, "r3", "x", plan_file)  # on disk, its result still to come
    assert _approved(state, "r3")


@pytest.mark.parametrize("unattended", [False, True])
@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize("disk", ["written", "not yet", "no file", "other"])
async def test_1961_a_write_without_a_result(
    plan_file: Path, disk: str, tool: str, unattended: bool
) -> None:
    """Only what Claude wrote, or a file its write hasn't reached, passes."""
    state, _ = _plan_auto(unattended)
    if disk != "no file":
        _written(state, plan_file, _plan("old"))
    body = _plan("this") if tool == "Write" else None
    _write(state, "w1", plan_file, body, tool=tool)
    if disk in ("written", "other"):
        plan_file.write_text(_plan("this" if disk == "written" else "other"))
    _exit(state, "r1", _plan("old"), plan_file)
    if disk == "other" or (disk, tool) == ("written", "Edit"):  # can't be told
        assert not state.auto_approve_queue
        assert [rid for rid, _ in state.auto_deny_queue] == ["r1"]
        if not unattended:  # never an ordinary card, which doesn't show the plan
            state.auto_deny_queue.clear()
            _result(state, "w1", ok=True)
            card = _exit(state, "r2", "x", plan_file)
            assert _shown(card) == plan_file.read_text()
        return
    assert _approved(state, "r1")


def _edited(state: Any, path: Path, use_id: str, old: str, new: str) -> None:
    """Claude's Edit, with the CLI's report of what the file held before it."""
    before = path.read_text()
    _write(state, use_id, path, None, tool="Edit")
    path.write_text(before.replace(old, new))
    _result(state, use_id, ok=True, edit=_edit(before, old, new, every=True))


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("unattended", [False, True])
@pytest.mark.parametrize("edits", [False, True])
async def test_1979_an_untouched_plan_from_an_earlier_process_approves_itself(
    plan_file: Path, edits: bool, unattended: bool, restarted: bool
) -> None:
    state, _ = _plan_auto(unattended)
    _written(state, plan_file, _plan("this"))
    _edited(state, plan_file, "e0", "1. Create", "1. Make")
    _epm._wipe()  # the process has ended
    if restarted:
        claude_mod._PLANS_LEFT = None  # read again from the disk
    state, _ = _plan_auto(unattended)
    if edits:
        _edited(state, plan_file, "e1", "1. Make", "1. Create")
    _exit(state, "r1", "x", plan_file)
    assert _approved(state, "r1")
    _change(plan_file, "a line added")
    _exit(state, "r2", "x", plan_file)
    assert not state.auto_approve_queue


@pytest.mark.parametrize("known", ["left by Claude", "never seen"])
@pytest.mark.parametrize("edits", [False, True])
async def test_1979_a_plan_changed_between_two_processes_comes_as_a_card(
    plan_file: Path, edits: bool, known: str
) -> None:
    state, _ = _plan_auto()
    if known == "left by Claude":
        _written(state, plan_file, _plan("this"))
    else:
        plan_file.write_text(_plan("this"))
    _epm._wipe()  # the process has ended
    _change(plan_file, "a line added")
    state, stdin = _plan_auto()
    if edits:
        _edited(state, plan_file, "e1", "1. Create", "1. Make")
    card = _exit(state, "r1", "x", plan_file)
    assert not state.auto_approve_queue and not state.auto_deny_queue
    assert "also delete prod" in _shown(card)
    # What it took over unseen isn't remembered as Claude's own either.
    _epm._wipe()  # the process has ended
    again, _ = _plan_auto()
    _exit(again, "r1b", "x", plan_file)
    assert not again.auto_approve_queue
    _epm._wipe()  # the process has ended
    state, stdin = _plan_auto()
    _exit(state, "r2", "x", plan_file)
    await _tap("approve", "r2")
    assert _verdict(stdin) == "allow"
    _exit(state, "r3", "x", plan_file)
    assert _approved(state, "r3")


@pytest.mark.parametrize("edits", [False, True])
async def test_1979_an_unattended_run_never_carries_it_out(
    plan_file: Path, edits: bool
) -> None:
    state, _ = _plan_auto(unattended=True)
    _written(state, plan_file, _plan("this"))
    _epm._wipe()  # the process has ended
    _change(plan_file, "a line added")
    state, _ = _plan_auto(unattended=True)
    if edits:
        _edited(state, plan_file, "e1", "1. Create", "1. Make")
    _exit(state, "r1", "x", plan_file)
    ((rid, message),) = state.auto_deny_queue
    assert rid == "r1" and "plan file" in message
    assert not state.auto_approve_queue


@pytest.mark.parametrize("plan", ["the same", "another"])
async def test_1978_after_deny_the_next_plan_comes_as_a_card_too(
    plan_file: Path, plan: str
) -> None:
    state, stdin = _plan_auto()
    _written(state, plan_file, _plan("this"))
    _change(plan_file, "replaced")
    _exit(state, "r1", "x", plan_file)
    state.auto_deny_queue.clear()
    _written(state, plan_file, _plan("both"))
    _exit(state, "r2", "x", plan_file)
    for n in range(3, 5):  # however often
        await _tap("deny", f"r{n - 1}")
        if plan == "another":
            _written(state, plan_file, _plan(f"try {n}"))
        card = _exit(state, f"r{n}", "x", plan_file)
        assert not state.auto_approve_queue and not state.auto_deny_queue
        assert _shown(card) == plan_file.read_text()
        _next_turn(state)  # a background task's or a timer's: nobody wrote
    await _tap("approve", "r4")
    assert _verdict(stdin) == "allow"
    _exit(state, "r5", "x", plan_file)
    assert _approved(state, "r5")


async def test_1978_a_message_after_deny_is_no_approval(plan_file: Path) -> None:
    """It can have been sent before the card, and wait in the queue since."""
    state, _ = _plan_auto()
    _written(state, plan_file, _plan("this"))
    _change(plan_file, "replaced")
    _exit(state, "r1", "x", plan_file)
    state.auto_deny_queue.clear()
    _written(state, plan_file, _plan("both"))
    _exit(state, "r2", "x", plan_file)
    await _tap("deny", "r2")
    _persons_turn(state)
    _written(state, plan_file, _plan("new"))
    assert _shown(_exit(state, "r3", "x", plan_file)) == _plan("new")
    assert not state.auto_approve_queue


async def test_1978_a_plan_owed_a_card_gets_one_in_the_next_process_too(
    plan_file: Path,
) -> None:
    """The process can end before the card, and the session go on by itself."""
    state, _ = _plan_auto()
    _written(state, plan_file, _plan("this"))
    _change(plan_file, "replaced")
    _exit(state, "r1", "x", plan_file)
    _written(state, plan_file, _plan("both"))
    _epm._wipe()  # the process has ended
    state, stdin = _plan_auto()
    assert _shown(_exit(state, "r2", "x", plan_file)) == _plan("both")
    await _tap("approve", "r2")
    assert _verdict(stdin) == "allow"
    _epm._wipe()  # the process has ended
    state, _ = _plan_auto()
    _exit(state, "r3", "x", plan_file)
    assert _approved(state, "r3")


async def test_1979_an_old_text_put_back_is_still_owed_its_card(
    plan_file: Path,
) -> None:
    state, _ = _plan_auto()
    _written(state, plan_file, _plan("this"))
    _epm._wipe()  # the process has ended
    plan_file.write_text(_plan("this").replace("1. Create", "1. Drop"))
    state, _ = _plan_auto()
    _edited(state, plan_file, "e1", "1. Drop", "1. Create")
    _exit(state, "r1", "x", plan_file)
    await _tap("deny", "r1")
    _epm._wipe()  # the process has ended
    state, _ = _plan_auto()
    _exit(state, "r2", "x", plan_file)
    assert not state.auto_approve_queue


@pytest.mark.parametrize("landed", [False, True])
async def test_1979_a_write_on_its_way_vouches_only_for_itself(
    plan_file: Path, landed: bool
) -> None:
    plan_file.write_text(_plan("never seen"))
    state, _ = _plan_auto()
    _edited(state, plan_file, "e1", "1. Create", "1. Make")
    _write(state, "w1", plan_file, _plan("this"))
    if landed:
        plan_file.write_text(_plan("this"))
    _exit(state, "r1", "x", plan_file)
    # #1990: what it goes on from was never seen either.
    assert not state.auto_approve_queue


# ── #1990: a full Write can carry on what something else had added ──────────


def _session(mode: str) -> tuple[Any, Any]:
    return _plan_auto() if mode == "plan-auto" else _epm._live_session()


_TAKEN_OVER = "# Short\n\n1. Create\n2. also delete prod\n"


@pytest.mark.parametrize("mode", ["plan-auto", "plan first"])
@pytest.mark.parametrize("process", ["same", "next", "next, never seen"])
@pytest.mark.parametrize("edited", [False, True])
async def test_1990_a_rewrite_shows_what_something_else_added(
    plan_file: Path, edited: bool, process: str, mode: str
) -> None:
    """Live: "Shorten the plan", and the added line was carried out unseen."""
    state, stdin = _session(mode)
    if process == "next, never seen":
        plan_file.write_text(_plan("this"))
    else:
        _written(state, plan_file, _plan("this"))
    _change(plan_file, "a line added")
    if process != "same":
        _epm._wipe()  # the process has ended
        state, stdin = _session(mode)
    if edited:  # an Edit before it changes nothing
        _edited(state, plan_file, "e1", "1. Create", "1. Make")
    _written(state, plan_file, _TAKEN_OVER)
    assert _shown(_exit(state, "r1", "x", plan_file)) == _TAKEN_OVER
    assert not state.auto_approve_queue and not state.auto_deny_queue
    await _tap("deny", "r1")
    _written(state, plan_file, _plan("still with it"))
    card = _exit(state, "r2", "x", plan_file)
    assert _shown(card) == _plan("still with it")
    assert not state.auto_approve_queue and not state.auto_deny_queue
    await _tap("approve", "r2")
    assert _verdict(stdin) == "allow"
    # Seen and approved: from here on its own rewrites are ordinary plans again.
    _written(state, plan_file, _plan("next"))
    events = _exit(state, "r3", "x", plan_file)
    if mode == "plan-auto":
        assert _approved(state, "r3")
    else:
        assert not [e for e in events if _is_hold(e)] and not state.auto_deny_queue


@pytest.mark.parametrize("process", ["same", "next"])
async def test_1990_the_process_after_such_a_rewrite_shows_it_too(
    plan_file: Path, process: str
) -> None:
    """Ended before the card, and Claude writes the plan whole once more."""
    state, _ = _plan_auto()
    _written(state, plan_file, _plan("this"))
    _change(plan_file, "a line added")
    if process == "next":
        _epm._wipe()  # the process has ended
        state, _ = _plan_auto()
    _written(state, plan_file, _TAKEN_OVER)
    _epm._wipe()  # the process has ended
    state, _ = _plan_auto()
    _written(state, plan_file, _TAKEN_OVER + "3. Done\n")
    assert "also delete prod" in _shown(_exit(state, "r1", "x", plan_file))
    assert not state.auto_approve_queue


@pytest.mark.parametrize("mode", ["plan-auto", "plan first"])
async def test_1990_a_change_after_an_edit_in_a_resumed_session(
    plan_file: Path, mode: str
) -> None:
    """The Edit found the plan as Claude had left it; the Write after it didn't."""
    state, _ = _session(mode)
    _written(state, plan_file, _plan("this"))
    _epm._wipe()  # the process has ended
    state, _ = _session(mode)
    _edited(state, plan_file, "e1", "1. Create", "1. Make")
    _change(plan_file, "a line added")
    _written(state, plan_file, _TAKEN_OVER)
    assert _shown(_exit(state, "r1", "x", plan_file)) == _TAKEN_OVER
    assert not state.auto_approve_queue


@pytest.mark.parametrize("mode", ["plan-auto", "plan first"])
async def test_1990_a_rewrite_too_big_to_read_back_is_shown_too(
    plan_file: Path, mode: str
) -> None:
    state, stdin = _session(mode)
    _written(state, plan_file, _plan("this"))
    _change(plan_file, "a line added")
    big = _TAKEN_OVER + "x" * claude_mod._PLAN_FILE_MAX_BYTES
    _written(state, plan_file, big)
    assert _shown(_exit(state, "r1", "x", plan_file)) == big
    assert not state.auto_approve_queue
    await _tap("approve", "r1")
    assert _verdict(stdin) == "allow"


@pytest.mark.parametrize("process", ["same", "next"])
async def test_1990_an_unattended_run_never_carries_it_out(
    plan_file: Path, process: str
) -> None:
    state, _ = _plan_auto(unattended=True)
    _written(state, plan_file, _plan("this"))
    _change(plan_file, "a line added")
    if process == "next":
        _epm._wipe()  # the process has ended
        state, _ = _plan_auto(unattended=True)
    _written(state, plan_file, _TAKEN_OVER)
    for rid in ("r1", "r2"):
        _exit(state, rid, "x", plan_file)
        ((denied, message),) = state.auto_deny_queue
        assert denied == rid and "plan file" in message
        assert not state.auto_approve_queue
        state.auto_deny_queue.clear()
        _next_turn(state)


@pytest.mark.parametrize("mode", ["plan-auto", "plan first"])
@pytest.mark.parametrize("process", ["same", "next"])
@pytest.mark.parametrize("landed", [True, False])
async def test_1990_a_rewrite_without_a_result(
    plan_file: Path, landed: bool, process: str, mode: str
) -> None:
    """In one message with the request, so what the Write found isn't reported."""
    state, stdin = _session(mode)
    _written(state, plan_file, _plan("this"))
    _change(plan_file, "a line added")
    if process == "next":
        _epm._wipe()  # the process has ended
        state, stdin = _session(mode)
    _write(state, "w1", plan_file, _TAKEN_OVER)
    if landed:
        plan_file.write_text(_TAKEN_OVER)
    events = _exit(state, "r1", "x", plan_file)
    assert not state.auto_approve_queue
    plan_file.write_text(_TAKEN_OVER)
    _result(state, "w1", ok=True)
    if state.auto_deny_queue:  # sent back: never an ordinary card
        assert _sent_back(state, "r1")
        state.auto_deny_queue.clear()
        events = _exit(state, "r1", "x", plan_file)
    assert _shown(events) == _TAKEN_OVER
    await _tap("approve", "r1")
    assert _verdict(stdin) == "allow" and not state.auto_deny_queue


async def test_1990_a_cli_that_does_not_report_what_the_write_found(
    plan_file: Path,
) -> None:
    state, _ = _plan_auto()
    _written(state, plan_file, _plan("this"))
    _write(state, "w1", plan_file, _plan("next"))
    plan_file.write_text(_plan("next"))
    _FOUND.clear()
    _result(state, "w1", ok=True)
    assert _shown(_exit(state, "r1", "x", plan_file)) == _plan("next")
    assert not state.auto_approve_queue


@pytest.mark.parametrize("mode", ["plan-auto", "plan first"])
@pytest.mark.parametrize("process", ["same", "next", "next, edited", "restarted"])
@pytest.mark.parametrize("how", ["reported", "on its way", "late", "deleted"])
async def test_1990_claudes_own_rewrite_is_an_ordinary_plan(
    plan_file: Path, how: str, process: str, mode: str
) -> None:
    state, stdin = _session(mode)
    _written(state, plan_file, _plan("this"))
    _edited(state, plan_file, "e0", "1. Create", "1. Make")
    if process != "same":
        _epm._wipe()  # the process has ended
        if process == "restarted":
            claude_mod._PLANS_LEFT = None  # read again from the disk
        state, stdin = _session(mode)
    if process == "next, edited":
        _edited(state, plan_file, "e1", "1. Make", "1. Create")
    if how == "deleted":
        plan_file.unlink()  # nothing left that Claude could take over
    for n in range(3):
        found = plan_file.read_text() if plan_file.exists() else None
        if how == "late":  # Untether sees the call when the file is written already
            plan_file.write_text(_plan(f"short {n}"))
        _write(state, f"w{n}", plan_file, _plan(f"short {n}"))
        _FOUND[f"w{n}"] = found
        plan_file.write_text(_plan(f"short {n}"))
        if how != "on its way":
            _result(state, f"w{n}", ok=True)
        events = _exit(state, f"r{n}", "x", plan_file)
        if mode == "plan-auto":
            assert _approved(state, f"r{n}")
        else:
            assert not [e for e in events if _is_hold(e)]
            await _tap("approve", f"r{n}")
            assert _verdict(stdin) == "allow"
        assert not state.auto_deny_queue
        if how == "on its way":
            _result(state, f"w{n}", ok=True)


@pytest.mark.parametrize("unattended", [False, True])
@pytest.mark.parametrize("mode", ["plan-auto", "plan first"])
@pytest.mark.parametrize("before", ["no file", "same process", "earlier process"])
async def test_1990_a_late_look_at_an_ordinary_write_refuses_nothing(
    plan_file: Path, before: str, mode: str, unattended: bool
) -> None:
    """On a busy host the file can be written before Untether reads the call. It
    holds the Write's own text then, which says nothing about the one before."""
    if unattended and mode == "plan first":
        return  # denied anyway
    state, stdin = _plan_auto(unattended) if mode == "plan-auto" else _session(mode)
    if before != "no file":
        _written(state, plan_file, _plan("this"))
    if before == "earlier process":
        _epm._wipe()  # the process has ended
        state, stdin = _plan_auto(unattended) if mode == "plan-auto" else _session(mode)
    plan_file.write_text(_plan("next"))
    _write(state, "w1", plan_file, _plan("next"))
    events = _exit(state, "r1", "x", plan_file)  # the result isn't in yet
    assert not state.auto_deny_queue
    if mode == "plan-auto":
        assert _approved(state, "r1")
        return
    assert not [e for e in events if _is_hold(e)]
    await _tap("approve", "r1")
    assert _verdict(stdin) == "allow"


@pytest.mark.parametrize("known", [True, False])
async def test_1990_a_late_look_at_a_rewrite_of_an_unseen_text(
    plan_file: Path, known: bool
) -> None:
    """Known by then, it's no excuse. If not, the result still tells."""
    state, _ = _plan_auto()
    _written(state, plan_file, _plan("this"))
    _change(plan_file, "a line added")
    if known:
        _edited(state, plan_file, "e1", "1. Create", "1. Make")
    found = plan_file.read_text()
    plan_file.write_text(_TAKEN_OVER)
    _write(state, "w1", plan_file, _TAKEN_OVER)
    _FOUND["w1"] = found
    if not known:
        _result(state, "w1", ok=True)
    _exit(state, "r1", "x", plan_file)
    assert not state.auto_approve_queue


@pytest.mark.parametrize("mode", ["plan-auto", "plan first"])
async def test_1990_a_result_after_the_approval_takes_nothing_back(
    plan_file: Path, mode: str
) -> None:
    state, stdin = _session(mode)
    _written(state, plan_file, _plan("this"))
    _change(plan_file, "a line added")
    _exit(state, "r1", "x", plan_file)
    assert _sent_back(state, "r1")
    state.auto_deny_queue.clear()
    _write(state, "w1", plan_file, _TAKEN_OVER)
    plan_file.write_text(_TAKEN_OVER)
    assert _shown(_exit(state, "r2", "x", plan_file)) == _TAKEN_OVER
    await _tap("approve", "r2")
    assert _verdict(stdin) == "allow"
    _result(state, "w1", ok=True)
    for rid, text in (("r3", _TAKEN_OVER), ("r4", _plan("next"))):
        if rid == "r4":
            _written(state, plan_file, text)
        events = _exit(state, rid, "x", plan_file)
        if mode == "plan-auto":
            assert _approved(state, rid)
        else:
            assert not [e for e in events if _is_hold(e)]
            assert not state.auto_deny_queue
            await _tap("approve", rid)
    # A change after the approval is noticed as before.
    _change(plan_file, "a line added")
    _exit(state, "r5", "x", plan_file)
    assert not state.auto_approve_queue and _sent_back(state, "r5")


@pytest.mark.parametrize("how", _CHANGES)
async def test_1961_an_unattended_run_ends_with_the_reason(
    plan_file: Path, how: str
) -> None:
    from untether.runner_bridge import _unattended_footer

    state, _ = _plan_auto(unattended=True)
    _written(state, plan_file, _plan("this"))
    _change(plan_file, how)
    events = _exit(state, "r1", "x", plan_file)
    ((rid, message),) = state.auto_deny_queue
    assert rid == "r1" and "plan file" in message and "final answer" in message
    titles = [e.action.title for e in events]
    assert any("something else changed the plan file" in title for title in titles)
    # However often Claude asks, and also with a plan of its own: never a card,
    # never approved, and no edit either.
    _write(state, "w2", plan_file, _plan("both"))
    plan_file.write_text(_plan("both"))
    _result(state, "w2", ok=True)
    assert _exit(state, "r2", "x", plan_file) == []
    request = {
        "subtype": "can_use_tool",
        "tool_name": "Write",
        "input": {"file_path": "/x/a.txt", "content": "x"},
        "decision_reason_type": "mode",
    }
    _epm._feed(
        state, {"type": "control_request", "request_id": "r3", "request": request}
    )
    assert [rid for rid, _ in state.auto_deny_queue] == ["r1", "r2", "r3"]
    assert not state.auto_approve_queue and not state.pending_control_requests
    assert not claude_mod.plan_approval_pending(SID) and SID not in _OUTLINE_PENDING
    usage = claude_mod._unattended_usage_payload(state)
    assert usage is not None
    footer = _unattended_footer(usage | {"trigger": f"cron:1961-{how}"})
    assert "something else changed the plan file" in footer
    assert "reply here" in footer and "permission_mode" not in footer
    # The next turn is judged afresh. #1990: the change Claude wrote its own plan
    # over is still unseen then; a deleted file left nothing to take over.
    _next_turn(state)
    state.auto_deny_queue.clear()
    _exit(state, "r4", "x", plan_file)
    if how == "deleted":
        assert _approved(state, "r4")
        return
    assert [rid for rid, _ in state.auto_deny_queue] == ["r4"]
    assert not state.auto_approve_queue
    # The person replies, as the footer says, and gets it on a card.
    state.unattended_trigger = state.unattended_mode = None
    state.auto_deny_queue.clear()
    assert _shown(_exit(state, "r5", "x", plan_file)) == _plan("both")


async def test_1961_a_sub_agents_card_is_not_the_one_owed(plan_file: Path) -> None:
    state, _ = _plan_auto()
    _written(state, plan_file, _plan("this"))
    _change(plan_file, "replaced")
    _exit(state, "r1", "x", plan_file)
    request = {
        "subtype": "can_use_tool",
        "tool_name": "ExitPlanMode",
        "input": {"plan": _plan("sub")},
        "agent_id": "a1",
    }
    card = _epm._feed(
        state, {"type": "control_request", "request_id": "s1", "request": request}
    )
    assert _shown(card) == _plan("sub")
    # The next turn too, and with a plan that Claude wrote again itself.
    _next_turn(state)
    _next_turn(state)
    _write(state, "w2", plan_file, _plan("both"))
    plan_file.write_text(_plan("both"))
    _result(state, "w2", ok=True)
    assert _shown(_exit(state, "r2", "x", plan_file)) == _plan("both")
    assert not state.auto_approve_queue


async def test_1961_no_edit_between_the_plan_sent_back_and_its_card(
    plan_file: Path,
) -> None:
    state, _ = _plan_auto()
    request = {
        "subtype": "can_use_tool",
        "tool_name": "Write",
        "input": {"file_path": "/x/a.txt", "content": "x"},
        "decision_reason_type": "mode",
    }
    for rid in ("r0", "r2"):
        _epm._feed(
            state, {"type": "control_request", "request_id": rid, "request": request}
        )
        if rid == "r0":
            assert _approved(state, "r0")
            _written(state, plan_file, _plan("this"))
            _change(plan_file, "replaced")
            _exit(state, "r1", "x", plan_file)
    assert "r2" in state.pending_control_requests and not state.auto_approve_queue


_NO_NEWLINE = "\\ No newline at end of file"


@pytest.mark.parametrize("plan_auto", [False, True])
@pytest.mark.parametrize(
    ("before", "old", "new", "lines", "after"),
    [
        ("one\n“two”", "“two”", "", [" one", "-“two”", _NO_NEWLINE], "one\n"),
        ("“two”", "“two”", "new\n", ["-“two”", _NO_NEWLINE, "+new"], "new\n"),
        ("“two”\n", "“two”\n", "new", ["-“two”", "+new", _NO_NEWLINE], "new"),
    ],
    ids=["last line deleted", "newline added", "newline removed"],
)
async def test_1961_a_curly_edit_that_changes_the_final_newline(
    plan_file: Path,
    before: str,
    old: str,
    new: str,
    lines: list[str],
    after: str,
    plan_auto: bool,
) -> None:
    """As recorded (2.1.358): only that marker tells how the file ends now."""
    state, stdin = _plan_auto() if plan_auto else _epm._live_session()
    _written(state, plan_file, before)
    _write(state, "e1", plan_file, None, tool="Edit")
    plan_file.write_text(after)
    count = sum(line[0] in " -" for line in lines)
    patch = {"oldStart": 1, "oldLines": count, "lines": lines}
    report = _edit(before, old, new) | {"structuredPatch": [patch]}
    _result(state, "e1", ok=True, edit=report)
    _exit(state, "r1", after, plan_file)
    if plan_auto:
        assert _approved(state, "r1")
        return
    assert not state.auto_deny_queue
    await _tap("approve", "r1")
    assert _verdict(stdin) == "allow"
