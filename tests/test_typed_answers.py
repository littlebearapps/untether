"""What typed text does while an agent's question is open (#1818, #1820, #1827):
through the main loop, for a question from any engine."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field, replace
from typing import Any

import pytest

from tests.test_telegram_bridge import _388_loop_cfg, _388_msg
from untether.interactive import questions, registry
from untether.interactive.registry import Decision, register
from untether.model import Action, ActionEvent, ResumeToken
from untether.progress import ProgressTracker
from untether.runner_bridge import (
    _ASK_ACTION_MODEL,
    _QUESTION_MESSAGES,
    ProgressEdits,
    register_ask_action_model,
)
from untether.runners.mock import Return, ScriptRunner
from untether.telegram.commands.ask_question import AskQuestionCommand
from untether.telegram.loop import run_main_loop
from untether.transport import MessageRef

pytestmark = pytest.mark.anyio

RID = "cx_typed"
SESSION = "01a1f1dc-09ac-7ec3-851e-ef00717cb6a2"
OTHER_SESSION = "01a1f1dc-09ac-7ec3-851e-ef00717cb6a3"


@dataclass
class _Responder:
    engine: str = "codex"
    callback_prefix: str = "ia"
    written: bool = True
    calls: list[Decision] = field(default_factory=list)

    def is_alive(self, session_key: str) -> bool:
        return True

    async def respond(
        self, request_id: str, session_key: str, decision: Decision
    ) -> bool:
        self.calls.append(decision)
        return self.written


@pytest.fixture
def responder() -> Iterator[_Responder]:
    made = _Responder()
    yield made
    registry.drop_session(f"codex:{SESSION}")
    questions._ASK_QUESTION_FLOWS.clear()
    questions._PENDING_ASK_REQUESTS.clear()
    questions._ANSWERED_ASK_FLOWS.clear()
    _QUESTION_MESSAGES.clear()
    _ASK_ACTION_MODEL.clear()


def _ask(responder: _Responder, *names: str) -> questions.AskQuestionState:
    asked = [
        {"question": f"{n}?", "options": [{"label": f"{n}1"}, {"label": f"{n}2"}]}
        for n in names
    ]
    register(
        RID,
        session_key=f"codex:{SESSION}",
        responder=responder,  # type: ignore[arg-type]
        tool_name="request_user_input",
        tool_input={"questions": asked},
        kind="ask",
    )
    flow = questions.AskQuestionState(request_id=RID, channel_id=123, questions=asked)
    questions._ASK_QUESTION_FLOWS[RID] = flow
    questions._PENDING_ASK_REQUESTS[RID] = (123, asked[0]["question"])
    return flow


def _runner() -> ScriptRunner:
    return ScriptRunner([Return(answer="ok")], engine="codex", resume_value="new")


def _typed(text: str, message_id: int, **changes: Any) -> Any:
    return replace(_388_msg(text, 1, message_id=message_id), **changes)


async def _drive(
    runner: ScriptRunner, *steps: Any, setup: Callable[[Any], None] | None = None
) -> Any:
    """Send messages through the loop; a callable step runs in between."""
    cfg, transport = _388_loop_cfg(runner, originator_only=False)
    cfg.bot_id = 999
    if setup is not None:
        setup(cfg)

    async def poller(_cfg: Any) -> AsyncIterator[Any]:
        for step in steps:
            if callable(step):
                step()
            else:
                yield step

    await run_main_loop(cfg, poller)
    return transport


def _texts(transport: Any) -> list[str]:
    return [c["message"].text for c in transport.send_calls]


def _buttons(message: Any) -> list[str]:
    markup = message.extra.get("reply_markup") or {}
    return [
        b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row
    ]


async def test_1818_typed_answers_step_through_every_question(
    responder: _Responder,
) -> None:
    flow = _ask(responder, "Tree", "Metal", "Cloth")
    tracker = ProgressTracker(engine="codex")
    tracker.note_event(
        ActionEvent(
            engine="codex",
            action=Action(
                id="q", kind="warning", title="old", detail={"inline_keyboard": {}}
            ),
            phase="started",
        )
    )
    register_ask_action_model(RID, tracker, "q")
    cards: list[str] = []

    def read_it() -> None:
        assert flow.shown_at is not None
        flow.shown_at -= 10
        cards.append(tracker.action_title("q") or "")

    runner = _runner()
    transport = await _drive(
        runner, _typed("Violet", 1), read_it, _typed("Gold", 2), read_it, _typed("W", 3)
    )
    assert [d.answers for d in responder.calls] == [
        {"Tree?": "Violet", "Metal?": "Gold", "Cloth?": "W"}
    ]
    assert runner.calls == []  # nothing ran as a prompt
    # #1817: the progress card moved on with each answer.
    assert cards == ["❓ Question 2 of 3: Metal?", "❓ Question 3 of 3: Cloth?"]
    asked = [c for c in transport.send_calls if _buttons(c["message"])]
    assert [_buttons(c["message"])[0] for c in asked] == [
        f"aq:opt:0:q1:{RID}",
        f"aq:opt:0:q2:{RID}",
    ]
    # #1820: each question message loses its buttons once it is answered.
    closed = {c["ref"].message_id: c["message"] for c in transport.edit_calls}
    assert set(closed) == {c["ref"].message_id for c in asked}
    for message in closed.values():
        assert _buttons(message) == [] and message.text.endswith("✅ Answered")
    assert RID not in _QUESTION_MESSAGES
    assert "↩️ Answered: W" in _texts(transport)


async def test_1818_the_next_question_is_not_answered_unread(
    responder: _Responder,
) -> None:
    """A thought sent as two messages: the second isn't question 2's answer."""
    flow = _ask(responder, "Tree", "Metal")
    transport = await _drive(_runner(), _typed("Elm", 1), _typed("or oak", 2))
    assert flow.answers == {"Tree?": "Elm"}
    assert responder.calls == []
    assert any("That's a new question" in t for t in _texts(transport))


async def test_1818_other_still_takes_a_quick_answer(responder: _Responder) -> None:
    """After a tap on Other the question has been read."""
    flow = _ask(responder, "Tree", "Metal")

    def tap_other() -> None:
        flow.awaiting_text = True

    await _drive(_runner(), _typed("Elm", 1), tap_other, _typed("Tin", 2))
    assert [d.answers for d in responder.calls] == [{"Tree?": "Elm", "Metal?": "Tin"}]


async def test_1818_a_failed_send_says_so(responder: _Responder) -> None:
    responder.written = False
    flow = _ask(responder, "Tree", "Metal")
    flow.current_index, flow.shown_at = 1, 0.0
    transport = await _drive(_runner(), _typed("Tin", 1))
    assert any("Failed to send answers" in t for t in _texts(transport))


async def test_1820_a_withdrawn_question_loses_its_buttons(
    responder: _Responder,
) -> None:
    """Codex or agy stops waiting: the row completes and the message closes."""
    _ask(responder, "Tree", "Metal")
    transport = await _drive(_runner(), _typed("Elm", 1))
    tracker = ProgressTracker(engine="codex")
    register_ask_action_model(RID, tracker, "q")
    edits = ProgressEdits(
        transport=transport,
        presenter=None,  # type: ignore[arg-type]
        channel_id=123,
        progress_ref=MessageRef(channel_id=123, message_id=5),
        tracker=tracker,
        started_at=0.0,
        clock=lambda: 0.0,
        last_rendered=None,
    )

    def done(action_id: str) -> ActionEvent:
        return ActionEvent(
            engine="codex",
            action=Action(id=action_id, kind="warning", title="x", detail={}),
            phase="completed",
            ok=False,
        )

    await edits.on_event(done("another row"))
    assert transport.edit_calls == []
    await edits.on_event(done("q"))
    (call,) = transport.edit_calls
    assert _buttons(call["message"]) == []
    assert call["message"].text.endswith("No longer needed")


async def test_1820_a_tap_on_the_card_closes_the_question_message(
    responder: _Responder,
) -> None:
    from tests.test_ask_user_question import _make_command_ctx

    flow = _ask(responder, "Tree", "Metal", "Cloth")
    transport = await _drive(_runner(), _typed("Elm", 1))
    ctx = _make_command_ctx(f"opt:0:q1:{RID}", channel_id=123)
    await AskQuestionCommand().handle(ctx)
    assert flow.current_index == 2
    (call,) = transport.edit_calls
    assert _buttons(call["message"]) == []


def _reply_to(session: str) -> dict[str, Any]:
    return {
        "reply_to_message_id": 50,
        "reply_to_text": f"done\n\n↩️ codex resume {session}",
        "reply_to_sender_id": 999,
        "reply_to_is_bot": True,
    }


@pytest.mark.parametrize("count", [1, 2], ids=["one-question", "two-questions"])
@pytest.mark.parametrize(
    ("message", "prompt"),
    [
        (_typed("/steer also add a docstring", 1), "also add a docstring"),
        (_typed("/queue then run the tests", 1), "then run the tests"),
        (_typed("/codex list the files", 1), "list the files"),
        (_typed("fix the bug", 1, **_reply_to(OTHER_SESSION)), "fix the bug"),
    ],
    ids=["steer", "queue", "directive", "reply-elsewhere"],
)
async def test_1827_a_new_prompt_is_never_the_answer(
    responder: _Responder, message: Any, prompt: str, count: int
) -> None:
    flow = _ask(responder, *("Tree", "Metal")[:count])
    runner = _runner()
    transport = await _drive(runner, message)
    assert responder.calls == [] and flow.answers == {}
    assert RID in questions._PENDING_ASK_REQUESTS
    assert not any("Answered" in t for t in _texts(transport))
    (call,) = runner.calls
    assert prompt in call[0]


@pytest.mark.parametrize(
    ("message", "answer"),
    [
        (_typed("Oak please", 1), "Oak please"),
        (_typed("Oak", 1, **_reply_to(SESSION)), "Oak"),
        # A mention or an unknown /word isn't a directive.
        (_typed("@alice_smith decides", 1), "@alice_smith decides"),
        (_typed("/usr/local is fine", 1), "/usr/local is fine"),
        # A directive with nothing after it can't be a prompt.
        (_typed("/codex", 1), "/codex"),
    ],
    ids=["plain", "reply-to-the-asker", "mention", "path", "bare"],
)
async def test_1827_an_answer_still_answers(
    responder: _Responder, message: Any, answer: str
) -> None:
    _ask(responder, "Tree")
    runner = _runner()
    await _drive(runner, message)
    assert [d.answer for d in responder.calls] == [answer]
    assert runner.calls == []


async def test_1827_after_other_the_text_is_the_answer(responder: _Responder) -> None:
    flow = _ask(responder, "Branch")
    flow.awaiting_text = True
    await _drive(_runner(), _typed("/codex on main", 1))
    assert [d.answers for d in responder.calls] == [{"Branch?": "/codex on main"}]


async def test_1827_the_card_names_the_session_when_the_registry_does_not(
    responder: _Responder,
) -> None:
    """Antigravity registers its gate run, not the conversation."""
    from types import SimpleNamespace

    from untether.runner_bridge import _KEYBOARD_ACTIONS, asking_session_is

    _ask(responder, "Tree")
    assert asking_session_is(RID, SESSION)
    assert not asking_session_is(RID, OTHER_SESSION)
    tracker = SimpleNamespace(resume=ResumeToken(engine="antigravity", value="conv-1"))
    _KEYBOARD_ACTIONS[RID] = (SimpleNamespace(tracker=tracker), "q")  # type: ignore
    try:
        assert asking_session_is(RID, "conv-1")
        assert not asking_session_is(RID, SESSION)
    finally:
        del _KEYBOARD_ACTIONS[RID]
