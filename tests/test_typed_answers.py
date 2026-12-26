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
    asked: list[str] = field(default_factory=list)

    def is_alive(self, session_key: str) -> bool:
        return True

    async def respond(
        self, request_id: str, session_key: str, decision: Decision
    ) -> bool:
        self.calls.append(decision)
        self.asked.append(request_id)
        return self.written


@pytest.fixture
def responder() -> Iterator[_Responder]:
    made = _Responder()
    yield made
    registry.drop_session(f"codex:{SESSION}")
    registry.drop_session(f"codex:{OTHER_SESSION}")
    questions._ASK_QUESTION_FLOWS.clear()
    questions._PENDING_ASK_REQUESTS.clear()
    questions._ANSWERED_ASK_FLOWS.clear()
    _QUESTION_MESSAGES.clear()
    _ASK_ACTION_MODEL.clear()


def _ask(
    responder: _Responder,
    *names: str,
    rid: str = RID,
    session: str = SESSION,
    thread: int | None = None,
) -> questions.AskQuestionState:
    asked = [
        {"question": f"{n}?", "options": [{"label": f"{n}1"}, {"label": f"{n}2"}]}
        for n in names
    ]
    register(
        rid,
        session_key=f"codex:{session}",
        responder=responder,  # type: ignore[arg-type]
        tool_name="request_user_input",
        tool_input={"questions": asked},
        kind="ask",
    )
    registry._REQUEST_TO_THREAD[rid] = thread
    flow = questions.AskQuestionState(request_id=rid, channel_id=123, questions=asked)
    questions._ASK_QUESTION_FLOWS[rid] = flow
    questions._PENDING_ASK_REQUESTS[rid] = (123, asked[0]["question"])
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


# Two runs in one chat, each with a question open.
RID2 = "cx_other"
_TOPIC = {"chat_type": "supergroup", "is_forum": True, "thread_id": 11}


def _open(rid: str) -> bool:
    return (
        rid in questions._PENDING_ASK_REQUESTS and rid in registry._REQUEST_TO_SESSION
    )


@pytest.mark.parametrize("where", [{}, _TOPIC], ids=["chat", "topic"])
@pytest.mark.parametrize("count", [1, 2], ids=["one-question", "two-questions"])
@pytest.mark.parametrize("tapped", [RID, RID2], ids=["first-card", "second-card"])
async def test_1818_other_sends_the_text_to_its_own_request(
    responder: _Responder, tapped: str, count: int, where: dict[str, Any]
) -> None:
    from tests.test_ask_user_question import _make_command_ctx

    names = ("Tree", "Metal")[:count]
    thread = where.get("thread_id")
    flows = {
        RID: _ask(responder, *names, thread=thread),
        RID2: _ask(responder, *names, rid=RID2, session=OTHER_SESSION, thread=thread),
    }
    other = RID2 if tapped == RID else RID
    # Other was tapped on the wrong card first, then on the right one.
    for rid in (other, tapped):
        await AskQuestionCommand().handle(
            _make_command_ctx(f"other:q0:{rid}", channel_id=123)
        )
    await _drive(_runner(), _typed("Wool", 1, **where))
    assert flows[tapped].answers == {"Tree?": "Wool"}
    assert responder.asked == ([tapped] if count == 1 else [])
    assert flows[other].answers == {} and flows[other].current_index == 0
    assert _open(other)


@pytest.mark.parametrize("where", [{}, _TOPIC], ids=["chat", "topic"])
@pytest.mark.parametrize("first", [1, 2], ids=["one-question", "two-questions"])
@pytest.mark.parametrize("second", [1, 2], ids=["then-one", "then-two"])
async def test_1818_a_second_message_never_answers_another_request(
    responder: _Responder, first: int, second: int, where: dict[str, Any]
) -> None:
    thread = where.get("thread_id")
    one = _ask(responder, *("Tree", "Metal")[:first], thread=thread)
    if first == 2:
        one.current_index, one.shown_at = 1, 0.0
    two = _ask(
        responder,
        *("Deploy", "Region")[:second],
        rid=RID2,
        session=OTHER_SESSION,
        thread=thread,
    )

    def later() -> None:
        assert responder.asked == [RID]
        assert two.answers == {} and _open(RID2)
        sent = [(at - 10, *rest) for at, *rest in questions._ANSWERS_SENT]
        questions._ANSWERS_SENT.clear()
        questions._ANSWERS_SENT.extend(sent)

    runner = _runner()
    transport = await _drive(
        runner,
        _typed("Elm", 1, **where),
        _typed("or oak", 2, **where),
        later,
        _typed("yes", 3, **where),
    )
    assert sum("That's a new question" in t for t in _texts(transport)) == 1
    assert runner.calls == []
    # Once it can have been read, the second request takes its answer.
    if second == 1:
        assert responder.asked == [RID, RID2]
        assert responder.calls[1].answer == "yes"
    else:
        assert two.answers == {"Deploy?": "yes"} and _open(RID2)


async def test_1818_another_topics_answer_holds_nothing(responder: _Responder) -> None:
    _ask(responder, "Tree", thread=11)
    _ask(responder, "Deploy", rid=RID2, session=OTHER_SESSION, thread=22)
    other_topic = {**_TOPIC, "thread_id": 22}
    await _drive(_runner(), _typed("Elm", 1, **_TOPIC), _typed("yes", 2, **other_topic))
    assert responder.asked == [RID, RID2]


async def test_1818_the_oldest_question_is_answered_whatever_its_kind(
    responder: _Responder,
) -> None:
    """An older question without options must not lose to a newer series."""
    _ask(responder, "Name")
    questions._ASK_QUESTION_FLOWS.clear()
    newer = _ask(responder, "Tree", "Metal", rid=RID2, session=OTHER_SESSION)
    await _drive(_runner(), _typed("Ann", 1))
    assert responder.asked == [RID]
    assert newer.answers == {} and _open(RID2)


def test_1818_text_waits_until_the_card_has_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In a busy group the card can show the answered question for seconds."""
    from types import SimpleNamespace

    from untether.telegram import tap_guard

    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(tap_guard.time, "monotonic", lambda: clock.now)

    def show(rid: str) -> None:
        markup = {"inline_keyboard": [[{"callback_data": f"aq:opt:0:q0:{rid}"}]]}
        tap_guard.note_buttons_sent(123, 5, markup)

    show(RID)
    clock.now += 60
    assert not tap_guard.text_was_for_another(123, RID, [])
    answered = [(RID, clock.now)]
    clock.now += 5  # still question 1 on the phone
    assert tap_guard.text_was_for_another(123, RID2, answered)
    show(RID2)
    clock.now += 1
    assert tap_guard.text_was_for_another(123, RID2, answered)
    clock.now += 1.5
    assert not tap_guard.text_was_for_another(123, RID2, answered)
    assert not tap_guard.text_was_for_another(123, RID, [(RID, clock.now)])


async def test_1827_a_reply_to_a_live_card_without_a_resume_line(
    responder: _Responder,
) -> None:
    """``show_resume_line = false``: the card is known by its message."""
    import anyio

    from untether.runners.mock import Wait

    _ask(responder, "Tree")
    release = anyio.Event()
    runner = ScriptRunner(
        [Wait(release), Return(answer="ok")],
        engine="codex",
        resume_value=OTHER_SESSION,
    )
    cfg, transport = _388_loop_cfg(runner, originator_only=False)
    cfg.bot_id, cfg.show_resume_line = 999, False

    async def poller(_cfg: Any) -> AsyncIterator[Any]:
        yield _typed("/codex long job", 1)
        with anyio.fail_after(10):
            while not runner.calls:
                await anyio.sleep(0.02)
        await anyio.sleep(0.2)
        card = transport.send_calls[0]["ref"].message_id
        reply = {
            "reply_to_message_id": card,
            "reply_to_text": "working · codex · 5s",
            "reply_to_sender_id": 999,
            "reply_to_is_bot": True,
        }
        yield _typed("also run lint", 2, **reply)
        await anyio.sleep(0.2)
        release.set()

    await run_main_loop(cfg, poller)
    assert responder.calls == [] and _open(RID)
    assert "also run lint" in runner.calls[-1][0]


def _tap_other(rid: str, sender_id: int) -> Any:
    from tests.test_ask_user_question import _make_command_ctx

    return AskQuestionCommand().handle(
        _make_command_ctx(f"other:q0:{rid}", channel_id=123, sender_id=sender_id)
    )


@pytest.mark.parametrize("count", [1, 2], ids=["one-question", "two-questions"])
@pytest.mark.parametrize("typist", [1, 2])
async def test_1818_other_belongs_to_the_person_who_tapped_it(
    responder: _Responder, typist: int, count: int
) -> None:
    """User 1 taps Other on one card, user 2 on the other; either may type
    first."""
    names = ("Tree", "Metal")[:count]
    flows = {
        1: _ask(responder, *names),
        2: _ask(responder, *names, rid=RID2, session=OTHER_SESSION),
    }
    await _tap_other(RID, 1)
    await _tap_other(RID2, 2)
    await _drive(_runner(), _typed("Wool", 1, sender_id=typist))
    other = 3 - typist
    assert flows[typist].answers == {"Tree?": "Wool"}
    assert flows[other].answers == {} and _open(flows[other].request_id)
    # The other person's Other still waits for them.
    assert questions.awaits_text_from(flows[other], other)
    assert not questions.awaits_text_from(flows[other], typist)


async def test_1818_someone_else_can_still_answer_an_open_question(
    responder: _Responder,
) -> None:
    """User 3 tapped nothing: their text goes to the question nobody is typing
    for, and to the only one when there is just one."""
    waiting = _ask(responder, "Tree")
    _ask(responder, "Deploy", rid=RID2, session=OTHER_SESSION)
    await _tap_other(RID, 1)
    await _drive(_runner(), _typed("yes", 1, sender_id=3))
    assert responder.asked == [RID2]
    assert questions.awaits_text_from(waiting, 1)
    questions._ANSWERS_SENT.clear()
    await _drive(_runner(), _typed("Oak", 2, sender_id=3))
    assert responder.asked == [RID2, RID]


@pytest.mark.parametrize("secret", [False, True])
async def test_1818_the_echo_names_the_question_when_several_are_open(
    responder: _Responder, secret: bool
) -> None:
    one = _ask(responder, "Which token=hunter2x tree")
    one.questions[0]["secret"] = secret
    _ask(responder, "Deploy", rid=RID2, session=OTHER_SESSION)

    def later() -> None:
        questions._ANSWERS_SENT.clear()

    transport = await _drive(_runner(), _typed("Elm", 1), later, _typed("yes", 2))
    first, second = _texts(transport)
    assert first.endswith("\nQuestion: Which token=[secret] tree?")
    assert ("Elm" in first) != secret
    assert second == "↩️ Answered: yes"  # the only one left


def _on_card(message_id: int, rid: str, *, for_s: float) -> None:
    import time

    from untether.telegram import tap_guard

    tap_guard._CARDS[(123, message_id)] = tap_guard._Card(
        f"q0:{rid}", since=time.monotonic() - for_s
    )


@pytest.mark.parametrize(
    ("own_card_for_s", "reply", "answered"),
    [
        (30.0, None, True),  # read long ago, on its own card
        (0.5, None, False),  # only just there
        (None, None, False),  # not on a card yet: the old one is still up
        (0.5, "card", True),
        (0.5, "session", True),
        (0.5, "wrong session", False),
    ],
)
async def test_1818_a_card_that_never_repaints_does_not_block_the_next_answer(
    responder: _Responder,
    own_card_for_s: float | None,
    reply: str | None,
    answered: bool,
) -> None:
    """The first card's edit was lost, so it shows its old buttons for ever."""
    import time

    _ask(responder, "Deploy", rid=RID2, session=OTHER_SESSION)
    _on_card(5, RID, for_s=60)
    questions._ANSWERS_SENT.append((time.monotonic() - 10, 123, None, RID))
    if own_card_for_s is not None:
        _on_card(6, RID2, for_s=own_card_for_s)
    message = {
        None: {},
        "card": {
            "reply_to_message_id": 6,
            "reply_to_text": "Deploy?",
            "reply_to_sender_id": 999,
            "reply_to_is_bot": True,
        },
        "session": _reply_to(OTHER_SESSION),
        "wrong session": _reply_to(SESSION),
    }[reply]
    transport = await _drive(_runner(), _typed("yes", 1, **message))
    assert responder.asked == ([RID2] if answered else [])
    held = any("That's a new question" in t for t in _texts(transport))
    assert held == (not answered and reply is None)
    if not answered:
        assert _open(RID2)


async def test_1827_a_reply_to_a_question_card_answers_that_question(
    responder: _Responder,
) -> None:
    """Not the oldest one."""
    _ask(responder, "Tree")
    _ask(responder, "Deploy", rid=RID2, session=OTHER_SESSION)
    _on_card(6, RID2, for_s=30)
    reply = {
        "reply_to_message_id": 6,
        "reply_to_text": "Deploy?",
        "reply_to_sender_id": 999,
        "reply_to_is_bot": True,
    }
    await _drive(_runner(), _typed("yes", 1, **reply))
    assert responder.asked == [RID2] and _open(RID)
