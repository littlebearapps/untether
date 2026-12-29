"""What typed text does while an agent's question is open (#1818, #1820, #1827):
through the main loop, for a question from any engine."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field, replace
from typing import Any

import anyio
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
    flow.asked_at -= 3600  # on the screen for long
    questions._ASK_QUESTION_FLOWS[rid] = flow
    questions._PENDING_ASK_REQUESTS[rid] = (123, asked[0]["question"])
    return flow


def _tracked(title: str) -> ProgressTracker:
    """RID's row on a progress card."""
    tracker = ProgressTracker(engine="codex")
    tracker.note_event(
        ActionEvent(
            engine="codex",
            action=Action(
                id="q", kind="warning", title=title, detail={"inline_keyboard": {}}
            ),
            phase="started",
        )
    )
    register_ask_action_model(RID, tracker, "q")
    return tracker


def _runner() -> ScriptRunner:
    return ScriptRunner([Return(answer="ok")], engine="codex", resume_value="new")


def _age_answers() -> None:
    """The latest answers came 10 s earlier."""
    sent = [(at - 10, *rest) for at, *rest in questions._ANSWERS]
    questions._ANSWERS.clear()
    questions._ANSWERS.extend(sent)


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
                await anyio.sleep(0.02)  # the replies are sent in the background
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
    tracker = _tracked("old")
    cards: list[str] = []

    def read_it() -> None:
        flow.asked_at -= 3600
        _age_answers()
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
        assert _buttons(message) == []
    # Only the last answer sends them all to the agent.
    ends = [closed[c["ref"].message_id].text.splitlines()[-1] for c in asked]
    assert ends == ["✅ Answer noted", "✅ Answered"]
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


@pytest.mark.parametrize("other", [False, True], ids=["plain", "after-other"])
async def test_1922_a_tap_that_is_being_handled_comes_first(
    responder: _Responder, other: bool
) -> None:
    """It had said "Selected" already, but the typed text was recorded."""
    flow = _ask(responder, "Tree", "Metal")
    flow.awaiting_text = other
    assert questions.claim_question(flow, "tap")
    reply = {} if other else {"reply_to_message_id": 6}
    _on_card(6, RID, for_s=30)
    transport = await _drive(_runner(), _typed("oak", 1, **reply))
    assert flow.answers == {} and flow.current_index == 0
    assert any("you just tapped counts" in t for t in _texts(transport))
    questions.release_question("tap")  # it failed: the question is open again
    await _drive(_runner(), _typed("oak", 2, **reply))
    assert flow.answers == {"Tree?": "oak"}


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
    flow.current_index = 1
    from untether.runner_bridge import note_question_message
    from untether.transport import RenderedMessage

    tracker = _tracked("old")
    cfg_transport = _388_loop_cfg(_runner(), originator_only=False)[1]
    ref = await cfg_transport.send(channel_id=123, message=RenderedMessage(text="q"))
    note_question_message(RID, cfg_transport, ref, "❓ Question 2 of 2: Metal?")
    transport = await _drive(_runner(), _typed("Tin", 1))
    assert any("Failed to send answers" in t for t in _texts(transport))
    # Neither the message nor the card claims it was answered.
    (call,) = cfg_transport.edit_calls
    for text in (call["message"].text, tracker.action_title("q") or ""):
        assert "Not delivered" in text and "nswered" not in text
    assert _buttons(call["message"]) == []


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
        one.current_index = 1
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
        _age_answers()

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


def test_1818_a_question_counts_from_when_telegram_took_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In a busy group the card can show the old question for seconds, and an
    edit can get lost."""
    from types import SimpleNamespace

    from untether.telegram import tap_guard

    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(tap_guard.time, "monotonic", lambda: clock.now)
    flow = questions.AskQuestionState(RID, 123, [{"question": "Tree?"}], asked_at=1000)
    monkeypatch.setitem(questions._ASK_QUESTION_FLOWS, RID, flow)

    def unread(arrived: float) -> bool:
        shown = tap_guard.first_shown(RID, 0)
        return questions.arrived_unread(RID, arrived, 2.0, shown)

    assert unread(1004)  # still not there
    assert not unread(1061)  # lost: never refused for ever
    clock.now = 1005.0
    markup = {"inline_keyboard": [[{"callback_data": f"aq:opt:0:q0:{RID}"}]]}
    tap_guard.note_buttons_sent(123, 5, markup)
    clock.now = 1020.0
    tap_guard.note_buttons_sent(123, 5, markup)  # a repaint doesn't count again
    tap_guard.note_buttons_sent(123, 6, markup)
    assert [unread(at) for at in (1004, 1006.9, 1007.1)] == [True, True, False]


async def test_1827_a_reply_to_a_live_card_without_a_resume_line(
    responder: _Responder,
) -> None:
    """``show_resume_line = false``: the card is known by its message."""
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
    questions._ANSWERS.clear()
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
        questions._ANSWERS.clear()

    transport = await _drive(_runner(), _typed("Elm", 1), later, _typed("yes", 2))
    first, second = _texts(transport)
    assert first.endswith("\nQuestion: Which token=[secret] tree?")
    assert ("Elm" in first) != secret
    assert second == "↩️ Answered: yes"  # the only one left


def _close_card(message_id: int) -> None:
    from untether.telegram import tap_guard

    tap_guard.note_buttons_sent(123, message_id, None)


def _on_card(message_id: int, rid: str, *, for_s: float, question: int = 0) -> None:
    import time

    from untether.telegram import tap_guard

    tap_guard._CARDS[(123, message_id)] = tap_guard._Card(
        f"q{question}:{rid}", (rid, question)
    )
    tap_guard._FIRST_SHOWN[(rid, question)] = time.monotonic() - for_s


@pytest.mark.parametrize(
    ("own_card_for_s", "reply", "answered"),
    [
        (30.0, None, True),  # read long ago, on its own card
        (0.5, None, False),  # only just there
        (None, None, False),  # not on a card yet: the old one is still up
        (0.5, "card", True),
        (0.5, "session", False),  # names the run, but was typed unread
        (30.0, "session", True),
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

    flow = _ask(responder, "Deploy", rid=RID2, session=OTHER_SESSION)
    flow.asked_at = time.monotonic() - 10
    _on_card(5, RID, for_s=60)
    questions._ANSWERS.append((time.monotonic() - 10, 123, None, RID))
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
    assert held == (not answered and reply != "wrong session")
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


def _reply(message_id: int, text: str) -> dict[str, Any]:
    return {
        "reply_to_message_id": message_id,
        "reply_to_text": text,
        "reply_to_sender_id": 999,
        "reply_to_is_bot": True,
    }


@pytest.mark.parametrize("where", ["typed text", "replied-to message"])
async def test_1827_a_named_session_beats_the_card_replied_to(
    responder: _Responder, where: str
) -> None:
    _ask(responder, "Tree")
    _ask(responder, "Deploy", rid=RID2, session=OTHER_SESSION)
    _on_card(6, RID2, for_s=30)
    line = f"codex resume {SESSION}"
    text, shown = ("Oak", f"❓ Deploy?\n\n↩️ {line}")
    if where == "typed text":
        text, shown = f"Oak\n{line}", "❓ Deploy?"
    await _drive(_runner(), _typed(text, 1, **_reply(6, shown)))
    assert responder.asked == [RID] and _open(RID2)


@pytest.mark.parametrize(
    ("shown", "card", "recorded"),
    [
        # Its text settles it, whatever the buttons say by now.
        ("❓ Question 1 of 3: Tree?", 1, False),
        ("❓ Question 1 of 3: Tree?\n\n✅ Answer noted", None, False),
        ("working · codex\n\n▸ ❓ Question 2 of 3: Metal?", 0, True),
        ("❓ Question 2 of 3: Metal?", None, True),
        # No text: what its buttons answer, or last answered.
        (None, 1, True),
        (None, 0, False),
        # Not a question at all: a notice, or the run's last answer.
        ("Type your answer as a reply...", None, True),
        ("done", 0, True),
    ],
)
@pytest.mark.parametrize("other", [False, True], ids=["plain", "after-other"])
async def test_1817_a_reply_answers_only_the_question_it_shows(
    responder: _Responder,
    shown: str | None,
    card: int | None,
    recorded: bool,
    other: bool,
) -> None:
    flow = _ask(responder, "Tree", "Metal", "Cloth")
    flow.current_index, flow.awaiting_text = 1, other
    if card is not None:
        _on_card(6, RID, for_s=30, question=card)
    reply = _reply(6, shown) if shown is not None else {"reply_to_message_id": 6}
    transport = await _drive(_runner(), _typed("Gold", 1, **reply))
    assert flow.answers == ({"Metal?": "Gold"} if recorded else {})
    refused = [t for t in _texts(transport) if "a different question" in t]
    assert len(refused) == (0 if recorded else 1)
    if refused:
        assert "The open one is: Metal?" in refused[0]
        assert flow.awaiting_text is other and _open(RID)


@pytest.mark.parametrize("known_card", [True, False], ids=["card", "text-only"])
async def test_1817_a_reply_to_an_old_question_never_answers_another_run(
    responder: _Responder, known_card: bool
) -> None:
    """The other run's question is older, so it used to get the text."""
    older = _ask(responder, "Deploy", rid=RID2, session=OTHER_SESSION)
    flow = _ask(responder, "Tree", "Metal")
    flow.current_index = 1
    if known_card:
        _on_card(6, RID, for_s=0, question=0)
        _close_card(6)
    message = _reply(6, "❓ Question 1 of 2: Tree?\n\n✅ Answer noted")
    transport = await _drive(_runner(), _typed("Elm", 1, **message))
    assert responder.asked == [] and flow.answers == {} and older.answers == {}
    assert any("The open one is: Metal?" in t for t in _texts(transport))


async def test_1817_a_reply_to_a_closed_question_answers_nothing(
    responder: _Responder,
) -> None:
    _ask(responder, "Deploy", rid=RID2, session=OTHER_SESSION)
    _on_card(6, "cx_gone", for_s=0)
    _close_card(6)
    await _drive(_runner(), _typed("Elm", 1, **_reply(6, "❓ Tree?\n\n✅ Answered")))
    assert responder.asked == [] and _open(RID2)


@pytest.mark.parametrize("ending", ["withdrawn", "answered by a tap", "none"])
async def test_1820_a_question_that_ends_while_its_message_is_sent(
    responder: _Responder, ending: str
) -> None:
    from untether.telegram.commands.ask_question import send_next_ask_question_message

    flow = _ask(responder, "Tree", "Metal", "Cloth")
    flow.current_index = 1
    transport = _388_loop_cfg(_runner(), originator_only=False)[1]
    send = transport.send

    async def slow_send(**kwargs: Any) -> Any:
        if ending == "withdrawn":
            registry.withdraw(RID, channel_id=123)
        elif ending != "none":
            questions.record_ask_answer(flow, "Gold")
        return await send(**kwargs)

    transport.send = slow_send
    await send_next_ask_question_message(
        transport, chat_id=123, user_msg_id=1, thread_id=None, flow=flow
    )
    if ending == "none":
        assert transport.edit_calls == [] and RID in _QUESTION_MESSAGES
        return
    (call,) = transport.edit_calls
    assert _buttons(call["message"]) == [] and RID not in _QUESTION_MESSAGES
    end = "No longer needed" if ending == "withdrawn" else "Answer noted"
    assert call["message"].text.endswith(end)


async def test_1820_a_kept_message_closes_with_the_question_it_shows(
    responder: _Responder,
) -> None:
    """Tapped on its own message, which then moves from question 2 to 3."""
    from tests.test_ask_user_question import _make_command_ctx
    from untether.runner_bridge import close_question_messages

    _ask(responder, "Tree", "Metal", "Cloth")
    transport = await _drive(_runner(), _typed("Elm", 1))
    ((_, ref, _),) = _QUESTION_MESSAGES[RID]
    ctx = _make_command_ctx(f"opt:0:q1:{RID}", channel_id=123)
    ctx.message = ref
    await AskQuestionCommand().handle(ctx)
    assert "Cloth?" in ctx.executor.edit.await_args.args[1].text
    assert transport.edit_calls == []
    await close_question_messages(RID, "⏹️ No longer needed")
    (call,) = transport.edit_calls
    assert "Question 3 of 3: Cloth?" in call["message"].text
    assert "Metal?" not in call["message"].text


@pytest.mark.parametrize("open_still", [True, False])
async def test_1820_the_hourly_sweep_keeps_an_open_questions_message(
    responder: _Responder, open_still: bool
) -> None:
    import time

    from untether.runner_bridge import _KEYBOARD_ACTIONS, sweep_stale_registries

    _ask(responder, "Tree", "Metal")
    transport = await _drive(_runner(), _typed("Elm", 1))
    tracker = _tracked("q")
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
    _KEYBOARD_ACTIONS[RID] = (edits, "q")
    from untether import runner_bridge

    runner_bridge._KEYBOARD_ACTIONS_TS[RID] = time.monotonic()
    if not open_still:
        registry._REQUEST_TO_SESSION.pop(RID)
    try:
        sweep_stale_registries(now=time.monotonic() + 4000)
        assert (RID in _ASK_ACTION_MODEL) == open_still
        assert (RID in _KEYBOARD_ACTIONS) == open_still
        assert (RID in _QUESTION_MESSAGES) == open_still  # a crashed run's goes too
        await edits.delete_ephemeral()
    finally:
        _KEYBOARD_ACTIONS.pop(RID, None)
        runner_bridge._KEYBOARD_ACTIONS_TS.pop(RID, None)
    assert len(transport.edit_calls) == (1 if open_still else 0)


@pytest.mark.parametrize("replied", [RID, RID2])
async def test_1817_two_runs_ask_the_same_question(
    responder: _Responder, replied: str
) -> None:
    """The card says whose it is; its words can't."""
    _ask(responder, "Deploy")
    _ask(responder, "Deploy", rid=RID2, session=OTHER_SESSION)
    _on_card(5, RID, for_s=30)
    _on_card(6, RID2, for_s=30)
    message = _reply(5 if replied == RID else 6, "❓ Deploy?")
    await _drive(_runner(), _typed("yes", 1, **message))
    assert responder.asked == [replied]
    assert _open(RID2 if replied == RID else RID)


async def test_1817_a_closed_card_with_the_same_question_answers_nothing(
    responder: _Responder,
) -> None:
    _ask(responder, "Deploy", rid=RID2, session=OTHER_SESSION)
    _on_card(5, "cx_gone", for_s=0)
    _close_card(5)
    message = _reply(5, "❓ Deploy?\n\n✅ Answered")
    transport = await _drive(_runner(), _typed("yes", 1, **message))
    assert responder.asked == [] and _open(RID2)
    assert any("a different question" in t for t in _texts(transport))


@pytest.mark.parametrize("other", [False, True], ids=["plain", "after-other"])
async def test_1817_an_unknown_card_that_two_runs_match_is_not_guessed(
    responder: _Responder, other: bool
) -> None:
    _ask(responder, "Deploy")
    flow = _ask(responder, "Deploy", rid=RID2, session=OTHER_SESSION)
    flow.awaiting_text = other
    transport = await _drive(_runner(), _typed("yes", 1, **_reply(7, "❓ Deploy?")))
    if other:
        assert responder.asked == [RID2]
    else:
        assert responder.asked == [] and _open(RID) and _open(RID2)
        assert any("More than one run asks that" in t for t in _texts(transport))


_LONG = "Which way? " + "It matters because of this. " * 8


@pytest.mark.parametrize(
    ("shown", "found"),
    [
        ("❓ {q}", True),
        ("▸ ❓ Which way? {rest} · 3m 47s", True),
        ("🔐 needs you\n\n❓ {q}\n\nThe agent is paused", True),
        ("⚠️ Too long to show in full: 90 are missing\n\n❓ Which way? It mat…", True),
        # The same first 60 characters, another ending.
        ("❓ {q} Really", False),
        ("❓ Which way? It matters because of this. It matters because", False),
        ("❓ Which way? It matters, though…", False),
        ("❓ …", False),
    ],
)
def test_1817_the_whole_question_is_compared(shown: str, found: bool) -> None:
    question = _LONG.strip()
    text = shown.format(q=question, rest=question.removeprefix("Which way? "))
    assert questions._shows_question(f"❓ {question}", text) is found


def test_1817_a_question_with_lines_is_compared_line_by_line() -> None:
    question = "❓ Question 1 of 2: Pick\n\n- one\n- two<br>three"
    shown = "▸ ❓ Question 1 of 2: Pick · 2m 05s\n\n• one\n• two\nthree\n\n🏷 x"
    assert questions._shows_question(question, shown)
    assert not questions._shows_question(question, shown.replace("three", "four"))
    assert not questions._shows_question(question, "❓ Question 1 of 2: Pick\n\n- one")


@pytest.mark.parametrize("count", [1, 2], ids=["one-question", "two-questions"])
async def test_1818_slow_replies_never_hold_up_another_chat(
    responder: _Responder, count: int
) -> None:
    """A busy outbox held the reply to an answer for 9 to 11 s, and no chat's
    updates were handled meanwhile."""
    flow = _ask(responder, *("Tree", "Metal")[:count])
    runner = _runner()
    cfg, transport = _388_loop_cfg(runner, originator_only=False)
    cfg.bot_id = 999
    release = anyio.Event()
    send = transport.send

    async def slow_send(**kwargs: Any) -> Any:
        if kwargs["channel_id"] == 123:
            await release.wait()
        return await send(**kwargs)

    transport.send = slow_send  # type: ignore[method-assign]
    seen: list[Any] = []

    async def poller(_cfg: Any) -> AsyncIterator[Any]:
        yield _typed("Elm", 1)
        # The answer is in before anything else is read.
        seen.append((dict(flow.answers), list(responder.asked)))
        if count == 2:
            yield _typed("or oak", 2)  # the next question isn't even sent yet
            seen.append(dict(flow.answers))
        yield replace(_typed("another chat", 3), chat_id=456)
        with anyio.fail_after(10):
            while not runner.calls:
                await anyio.sleep(0.01)
        assert not release.is_set()
        release.set()

    await run_main_loop(cfg, poller)
    if count == 2:
        assert seen == [({"Tree?": "Elm"}, []), {"Tree?": "Elm"}]
        assert any("That's a new question" in t for t in _texts(transport))
        assert any("Question 2 of 2: Metal?" in t for t in _texts(transport))
    else:
        assert seen == [({}, [RID])]
        assert "↩️ Answered: Elm" in _texts(transport)
    assert "another chat" in runner.calls[0][0]


async def test_1818_an_answer_can_beat_the_message_that_asks(
    responder: _Responder,
) -> None:
    """The last question is answered before its own message is even started."""
    flow = _ask(responder, "Tree", "Metal")
    cfg, transport = _388_loop_cfg(_runner(), originator_only=False)

    async def poller(_cfg: Any) -> AsyncIterator[Any]:
        yield _typed("Elm", 1)
        flow.awaiting_text = True
        yield _typed("Tin", 2)

    await run_main_loop(cfg, poller)
    assert [d.answers for d in responder.calls] == [{"Tree?": "Elm", "Metal?": "Tin"}]
    assert not any(_buttons(c["message"]) for c in transport.send_calls)


def _shown(message_id: int, rid: str, *, ago: float, question: int = 0) -> None:
    """The question first came on the screen *ago* seconds ago."""
    _on_card(message_id, rid, for_s=ago, question=question)


@pytest.mark.parametrize("late_by", [0.0, 4.0], ids=["now", "4s"])
@pytest.mark.parametrize(
    ("after_shown", "answers"),
    [(-9.0, False), (-0.5, False), (0.5, False), (1.9, False), (2.1, True)],
)
@pytest.mark.parametrize("order", [(RID, RID2), (RID2, RID)], ids=["first", "second"])
async def test_1818_arrival_decides_however_late_it_is_handled(
    responder: _Responder,
    order: tuple[str, str],
    after_shown: float,
    answers: bool,
    late_by: float,
) -> None:
    """Live: "Quince" answered one run, and "or mango", sent before the other
    run's question was up, was handled 4 s later and answered that one."""
    import time

    names = {RID: ("Fruit", SESSION), RID2: ("Deploy", OTHER_SESSION)}
    for rid in (RID, RID2):
        name, session = names[rid]
        _ask(responder, name, rid=rid, session=session)
    done, open_now = order
    now = time.monotonic()
    arrived = now - late_by
    questions._ANSWERS.append((arrived - 60, 123, None, done))
    questions._ASK_QUESTION_FLOWS.pop(done)
    questions._PENDING_ASK_REQUESTS.pop(done)
    questions._ASK_QUESTION_FLOWS[open_now].asked_at = arrived - after_shown - 1
    _shown(6, open_now, ago=now - (arrived - after_shown))
    runner = _runner()
    transport = await _drive(runner, _typed("or mango", 2, received_at=arrived))
    assert responder.asked == ([open_now] if answers else [])
    held = [t for t in _texts(transport) if "That's a new question" in t]
    assert len(held) == (0 if answers else 1)
    assert runner.calls == []
    if not answers:
        # Never refused for ever: once it can have been read, and 2 s after the
        # refused one (#1865), it is taken.
        read_at = max(arrived, arrived - after_shown) + 2.1
        await _drive(_runner(), _typed("yes", 3, received_at=read_at))
        assert responder.asked == [open_now]


@pytest.mark.parametrize("count", [1, 2], ids=["one-question", "two-questions"])
@pytest.mark.parametrize("order", [(RID, RID2), (RID2, RID)], ids=["first", "second"])
async def test_1818_the_rest_of_an_answer_never_answers_a_question_long_open(
    responder: _Responder, order: tuple[str, str], count: int
) -> None:
    """The other run's question has been up for long, but the second message
    came half a second after the first. Both are handled 5 s late."""
    import time

    first, other = order
    for rid, session in ((RID, SESSION), (RID2, OTHER_SESSION)):
        # The last of its questions, for the one that is answered.
        names = ("Tree", "Deploy")[-count:] if rid == first else ("Deploy",)
        flow = _ask(responder, *names, rid=rid, session=session)
        flow.current_index = len(names) - 1
        _shown(5 if rid == RID else 6, rid, ago=60, question=flow.current_index)
    now = time.monotonic()
    aimed = _reply(5 if first == RID else 6, "❓ Deploy?")
    await _drive(
        _runner(),
        _typed("Quince", 1, received_at=now - 5, **aimed),
        _typed("or mango", 2, received_at=now - 4.5),
    )
    assert responder.asked == [first] and _open(other)
    await _drive(_runner(), _typed("yes", 3, received_at=now - 2.4))
    assert responder.asked == [first, other]


@pytest.mark.parametrize(("after_shown", "taken"), [(-3.0, False), (2.1, True)])
async def test_1818_the_next_question_counts_from_its_own_card(
    responder: _Responder, after_shown: float, taken: bool
) -> None:
    import time

    flow = _ask(responder, "Tree", "Metal", "Cloth")
    flow.current_index = 1
    _shown(6, RID, ago=10, question=1)
    _shown(5, RID, ago=90, question=0)
    arrived = time.monotonic() - 10 + after_shown
    await _drive(_runner(), _typed("Tin", 1, received_at=arrived))
    assert flow.answers == ({"Metal?": "Tin"} if taken else {})


async def test_1818_an_answer_by_button_counts_from_the_tap(
    responder: _Responder,
) -> None:
    """The tap was handled 4 s late; the message came 3 s after the tap."""
    import time

    from tests.test_ask_user_question import _make_command_ctx

    for rid, session in ((RID, SESSION), (RID2, OTHER_SESSION)):
        _ask(responder, "Deploy", rid=rid, session=session)
        _shown(5 if rid == RID else 6, rid, ago=60)
    now = time.monotonic()
    ctx = _make_command_ctx(f"opt:0:q0:{RID}", channel_id=123)
    ctx.received_at = now - 4
    await AskQuestionCommand().handle(ctx)
    await _drive(_runner(), _typed("yes", 1, received_at=now - 2.5))
    assert responder.asked == [RID]
    await _drive(_runner(), _typed("yes", 2, received_at=now - 0.4))
    assert responder.asked == [RID, RID2]


@pytest.mark.parametrize(("ago", "taken"), [(0.5, False), (30.0, True)])
async def test_1818_a_reply_to_a_card_that_only_just_moved_on(
    responder: _Responder, ago: float, taken: bool
) -> None:
    """It pointed at the question before, on the same message."""
    import time

    from untether.telegram import tap_guard

    flow = _ask(responder, "Tree", "Metal", "Cloth")
    flow.current_index = 1
    _shown(6, RID, ago=ago, question=1)
    card = tap_guard._CARDS[(123, 6)]
    card.left, card.left_at = f"q0:{RID}", time.monotonic() - ago
    message = {"reply_to_message_id": 6}
    await _drive(_runner(), _typed("Tin", 1, **message))
    assert flow.answers == ({"Metal?": "Tin"} if taken else {})


async def test_1818_a_question_not_on_the_screen_yet_takes_no_text(
    responder: _Responder,
) -> None:
    """Claude's question without options has no flow, only its request."""
    import time

    _ask(responder, "Deploy")
    questions._ASK_QUESTION_FLOWS.clear()
    questions.note_question_asked(RID)
    early = time.monotonic() - 3
    transport = await _drive(_runner(), _typed("or mango", 1, received_at=early))
    assert responder.asked == []
    assert any("That's a new question" in t for t in _texts(transport))
    questions._ASKED_AT[RID] -= 61  # its edit was lost: not refused for ever
    await _drive(_runner(), _typed("yes", 2))
    assert responder.asked == [RID]


_ENGINES = {"claude": "claude_control", "codex": "ia", "antigravity": "ia"}


async def _message_about(kind: str, engine: str, rid: str) -> tuple[int, str, Any]:
    """Send one of our messages about *rid*'s open question (an approval when
    it has none) the real way. Its id, its text and the run's card."""
    from types import SimpleNamespace

    from tests.test_exec_bridge import _Overlap1793
    from untether.telegram import tap_guard

    chat = _Overlap1793()
    chat.edits.tracker.engine = engine
    chat.transport._next_id = 700 + 50 * (rid == RID2)
    question = questions.open_question_text(rid)
    text = f"❓ {question}"
    if kind in ("card", "question without options"):
        data = f"{_ENGINES[engine]}:approve:{rid}"
        if kind == "card":
            flow = questions._ASK_QUESTION_FLOWS[rid]
            data = questions.get_question_option_buttons(flow)[0][0]["callback_data"]
        message_id = 700 + (rid == RID2)
        markup = {"inline_keyboard": [[{"text": "x", "callback_data": data}]]}
        tap_guard.note_buttons_sent(123, message_id, markup)
        return message_id, text, chat.edits
    if kind == "push":
        detail = {"ask_question": question} if question else {}
        async with anyio.create_task_group() as tg:
            tg.start_soon(chat.edits.run)
            await chat.ask(rid, **detail)
            chat.edits.signal_send.close()
    else:
        info: Any = SimpleNamespace(request_id=rid, kind="ask")
        await chat.edits._send_approval_reminder("Still waiting", info, 5)
    (sent,) = chat.transport.send_calls
    return sent["ref"].message_id, sent["message"].text, chat.edits


_KINDS = ["card", "question without options", "push", "reminder"]


@pytest.mark.parametrize("engine", _ENGINES)
@pytest.mark.parametrize("kind", _KINDS)
@pytest.mark.parametrize("replied", [RID, RID2], ids=["older", "newer"])
async def test_1817_a_reply_to_any_message_is_for_its_own_question(
    responder: _Responder, engine: str, kind: str, replied: str
) -> None:
    """Live: the reply to one run's push "Question from Codex: Which animal?"
    was recorded for the other run."""
    refs = {}
    for rid, session in ((RID, SESSION), (RID2, OTHER_SESSION)):
        _ask(responder, "Deploy", rid=rid, session=session)
        refs[rid] = await _message_about(kind, engine, rid)
    message_id, text, _edits = refs[replied]
    assert refs[RID][0] != refs[RID2][0]
    await _drive(_runner(), _typed("yes", 1, **_reply(message_id, text)))
    assert responder.asked == [replied]
    assert _open(RID2 if replied == RID else RID)


@pytest.mark.parametrize("engine", _ENGINES)
@pytest.mark.parametrize("kind", _KINDS)
@pytest.mark.parametrize("now", ["closed", "on the next question"])
async def test_1817_a_reply_to_a_question_that_is_over_is_not_recorded(
    responder: _Responder, engine: str, kind: str, now: str
) -> None:
    if kind == "question without options" and now != "closed":
        pytest.skip("one question only")
    other = _ask(responder, "Region", rid=RID2, session=OTHER_SESSION)
    flow = _ask(responder, "Deploy", "Metal", "Cloth")
    message_id, text, _edits = await _message_about(kind, engine, RID)
    if now == "closed":
        questions._ASK_QUESTION_FLOWS.pop(RID)
        questions._PENDING_ASK_REQUESTS.pop(RID)
        _close_card(message_id)
    else:
        flow.current_index = 1
    runner = _runner()
    transport = await _drive(runner, _typed("yes", 1, **_reply(message_id, text)))
    assert responder.asked == [] and runner.calls == []
    assert flow.answers == {} and other.answers == {}
    (told,) = [t for t in _texts(transport) if "a different question" in t]
    assert ("Region?" if now == "closed" else "Metal?") in told
    # That notice names the open question, so a reply to it answers it.
    (sent,) = [c for c in transport.send_calls if c["message"].text == told]
    notice = _reply(sent["ref"].message_id, told)
    await _drive(_runner(), _typed("late", 2, **notice))
    assert responder.asked == ([RID2] if now == "closed" else [])
    assert flow.answers == ({} if now == "closed" else {"Metal?": "late"})


@pytest.mark.parametrize("engine", _ENGINES)
@pytest.mark.parametrize("kind", ["question without options", "push", "reminder"])
async def test_1817_a_reply_to_an_approval_answers_no_other_question(
    responder: _Responder, engine: str, kind: str
) -> None:
    """An approval's push, reminder and card: the text is an ordinary message."""
    _ask(responder, "Region", rid=RID2, session=OTHER_SESSION)
    message_id, text, _edits = await _message_about(kind, engine, "cx_approval")
    reply = _reply(message_id, text.replace("❓", "🔐"))
    runner = _runner()
    await _drive(runner, _typed("not on prod", 1, **reply))
    assert responder.asked == [] and _open(RID2)
    assert "not on prod" in runner.calls[0][0]


async def test_1817_a_reply_to_the_echo_of_an_answer(responder: _Responder) -> None:
    """The echo "Answered: Elm" stays that question's: the text isn't the other run's."""
    _ask(responder, "Tree")
    other = _ask(responder, "Region", rid=RID2, session=OTHER_SESSION)
    transport = await _drive(_runner(), _typed("Elm", 1))
    (echo,) = [c for c in transport.send_calls if "Answered" in c["message"].text]
    reply = _reply(echo["ref"].message_id, echo["message"].text)
    transport = await _drive(_runner(), _typed("I meant oak", 2, **reply))
    assert responder.asked == [RID] and other.answers == {} and _open(RID2)
    assert any("The open one is: Region?" in t for t in _texts(transport))


async def test_1817_records_go_with_the_run_and_stay_bounded(
    responder: _Responder,
) -> None:
    from untether.telegram import tap_guard

    _ask(responder, "Deploy")
    for kind in ("push", "reminder"):
        message_id, _text, edits = await _message_about(kind, "codex", RID)
        about = tap_guard.message_about(123, message_id)
        assert about is not None
        assert (about.request_id, about.question) == (RID, 0)
        await edits.delete_ephemeral()
        assert tap_guard.message_about(123, message_id) is None
    for n in range(tap_guard._CARDS_MAX + 40):
        tap_guard.note_notice(123, n, "r", 0)
        markup = {"inline_keyboard": [[{"callback_data": f"aq:opt:0:q0:r{n}"}]]}
        tap_guard.note_buttons_sent(124, n, markup)
        questions.note_question_asked(f"r{n}")
    assert len(tap_guard._NOTICES) == tap_guard._CARDS_MAX
    assert len(tap_guard._FIRST_SHOWN) == tap_guard._CARDS_MAX
    assert len(questions._ASKED_AT) == questions._ANSWERED_ASK_FLOWS_MAX


class _Undelivered:
    """Telegram refuses every send and edit."""

    def __init__(self, how: str) -> None:
        self.how = how

    async def send(self, *args: Any, **kwargs: Any) -> None:
        if self.how == "raises":
            raise RuntimeError("no")

    edit = send


@pytest.mark.parametrize("how", ["returns nothing", "raises"])
@pytest.mark.parametrize("path", ["typed", "tapped"])
async def test_1818_a_question_that_was_never_displayed_takes_no_text(
    responder: _Responder, monkeypatch: pytest.MonkeyPatch, path: str, how: str
) -> None:
    import contextlib
    import time

    from tests.test_ask_user_question import _make_command_ctx
    from untether.telegram.commands.ask_question import send_next_ask_question_message

    flow = _ask(responder, "Tree", "Metal", "Cloth")
    with contextlib.suppress(RuntimeError):
        if path == "typed":
            questions.record_ask_answer(flow, "Elm")
            await send_next_ask_question_message(
                _Undelivered(how),  # type: ignore[arg-type]
                chat_id=123,
                user_msg_id=1,
                thread_id=None,
                flow=flow,
            )
        else:
            ctx = _make_command_ctx(f"opt:0:q0:{RID}", channel_id=123)
            ctx.executor = _Undelivered(how)
            await AskQuestionCommand().handle(ctx)
    assert flow.current_index == 1
    now = time.monotonic()
    transport = await _drive(_runner(), _typed("Tin", 2, received_at=now + 5))
    assert "Metal?" not in flow.answers
    assert any("That's a new question" in t for t in _texts(transport))
    # Once Telegram has taken it, it counts from there.
    _shown(6, RID, ago=0, question=1)
    later = now + 5 + 2.1  # and from the refused one (#1865)
    await _drive(_runner(), _typed("Tin", 3, received_at=later))
    assert flow.answers["Metal?"] == "Tin"


@pytest.mark.parametrize(
    ("quote", "body", "recorded"),
    [
        # The card moved on after the words were picked.
        ("Tree?", "❓ Question 2 of 3: Metal?", False),
        ("❓ Question 1 of 3: Tree? · 2m 05s", "❓ Question 2 of 3: Metal?", False),
        # An earlier question that the message still shows as well.
        ("Tree?", "✓ ❓ Question 1 of 3: Tree?\n❓ Question 2 of 3: Metal?", False),
        # Another request's question, on the same card a moment ago.
        ("Deploy?", "❓ Question 2 of 3: Metal?", False),
        ("Metal?", "❓ Question 2 of 3: Metal?", True),
        ("Question 2 of 3: Metal? · 5s", "▸ ❓ Question 2 of 3: Metal? · 9s", True),
        ("Metal?\n🏷 codex", "❓ Question 2 of 3: Metal?\n🏷 codex", True),
        ("codex", "❓ Question 2 of 3: Metal?\n🏷 codex", True),
    ],
)
@pytest.mark.parametrize("other", [False, True], ids=["plain", "after-other"])
async def test_1817_a_quote_from_an_earlier_question_records_nothing(
    responder: _Responder, quote: str, body: str, recorded: bool, other: bool
) -> None:
    flow = _ask(responder, "Tree", "Metal", "Cloth")
    flow.current_index, flow.awaiting_text = 1, other
    _shown(6, RID, ago=30, question=1)
    message = {**_reply(6, body), "reply_quote_text": quote}
    transport = await _drive(_runner(), _typed("Gold", 1, **message))
    assert flow.answers == ({"Metal?": "Gold"} if recorded else {})
    told = any("The open one is: Metal?" in t for t in _texts(transport))
    assert told is not recorded


@pytest.mark.parametrize("secret", [True, False], ids=["secret", "ordinary"])
@pytest.mark.parametrize("path", ["one question", "after Other", "series", "tapped"])
async def test_1818_a_secret_that_was_not_delivered_is_never_a_prompt(
    responder: _Responder, path: str, secret: bool
) -> None:
    from tests.test_ask_user_question import _make_command_ctx

    responder.written = False
    flow = _ask(responder, *(("Tree", "Token") if path == "series" else ("Token",)))
    flow.questions[-1]["secret"] = secret
    flow.current_index = len(flow.questions) - 1
    flow.awaiting_text = path == "after Other"
    tracker = _tracked("old")
    runner = _runner()
    if path == "tapped":
        ctx = _make_command_ctx(f"opt:0:q0:{RID}", channel_id=123)
        result = await AskQuestionCommand().handle(ctx)
        assert result is not None
        said = [result.text, tracker.action_title("q") or ""]
    else:
        transport = await _drive(runner, _typed("hunter2-chat", 1))
        said = _texts(transport)
        if path != "one question":
            said.append(tracker.action_title("q") or "")
    assert len(responder.calls) == 1
    if secret:
        assert runner.calls == []  # it used to run as a prompt
        assert any("Codex has to ask for it again" in t for t in said)
        assert not any("Send your answer as a normal message" in t for t in said)
        assert not any("hunter2-chat" in t for t in said)
    elif path != "one question":
        assert any("Send your answer as a normal message" in t for t in said)


_ROUTES = ["tap", "typed", "reply", "other"]


@pytest.mark.parametrize("where", [{}, _TOPIC], ids=["chat", "topic"])
@pytest.mark.parametrize("behind", ["older", "newer"])
@pytest.mark.parametrize("place", ["single", "first", "last"])
@pytest.mark.parametrize("route", _ROUTES)
async def test_1818_nothing_quick_answers_a_different_question(
    responder: _Responder,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    place: str,
    behind: str,
    where: dict[str, Any],
) -> None:
    """The first answer by every route, on a single question or in a series,
    with the other run's question long open. The next message is only an answer
    once it can be one: live, "or mango" deleted the backups."""
    import time

    from untether.telegram.types import TelegramCallbackQuery

    thread = where.get("thread_id")
    names = ("Fruit",) if place == "single" else ("Fruit", "Metal", "Cloth")
    order = [RID2, RID] if behind == "older" else [RID, RID2]
    for rid in order:
        if rid == RID:
            flow = _ask(responder, *names, thread=thread)
        else:
            other = _ask(
                responder, "Delete", rid=RID2, session=OTHER_SESSION, thread=thread
            )
    index = {"single": 0, "first": 0, "last": 2}[place]
    flow.current_index = index
    _shown(5, RID, ago=60, question=index)
    _shown(6, RID2, ago=60)
    now = time.monotonic()

    def tap(data: str) -> TelegramCallbackQuery:
        message = {"message_id": 5, "message_thread_id": thread}
        return TelegramCallbackQuery(
            transport="telegram",
            chat_id=123,
            message_id=5,
            callback_query_id="cb",
            data=data,
            sender_id=1,
            raw={"message": message | {"is_topic_message": thread is not None}},
            received_at=now - 10,
        )

    # A plain message goes to the oldest question: there the run's own, or it
    # is the reply that says which one is meant.
    name = f"❓ {names[index]}?"
    if len(names) > 1:
        name = f"❓ Question {index + 1} of 3: {names[index]}?"
    typed = {"received_at": now - 10, **where}
    if route == "reply" or (route == "typed" and behind == "older"):
        typed |= _reply(5, name)
    if route == "tap":
        first: list[Any] = [tap(f"aq:opt:0:q{index}:{RID}")]
    elif route == "other":
        wait = lambda: None  # noqa: E731 — the tap is handled in the background
        first = [tap(f"aq:other:q{index}:{RID}"), wait, _typed("Quince", 1, **typed)]
    else:
        first = [_typed("Quince", 1, **typed)]

    def quick_one_was_held() -> None:
        assert len(flow.answers) == 1 or RID in responder.asked
        assert other.answers == {} and _open(RID2)
        assert RID2 not in responder.asked
        assert len(flow.answers) <= 1

    runner = _runner()
    # The quick one straight behind: before the tap itself has been handled.
    transport = await _drive(
        runner,
        *first,
        _typed("or mango", 2, received_at=now - 9.5, **where),
        quick_one_was_held,
    )
    assert runner.calls == []
    assert sum("That's a new question" in t for t in _texts(transport)) == 1
    if place == "first":
        assert list(flow.answers) == ["Fruit?"] and flow.current_index == 1
        _shown(5, RID, ago=time.monotonic() - now + 8, question=1)
    # The slow one is taken: by the oldest question that is still open.
    runner = _runner()
    await _drive(runner, _typed("yes", 3, received_at=now - 5, **where))
    assert runner.calls == []
    if place == "first" and behind == "newer":
        assert flow.answers.get("Metal?") == "yes" and _open(RID2)
    else:
        assert responder.asked[-1] == RID2 and not _open(RID2)


@pytest.mark.parametrize("how", ["reply", "other"])
async def test_1818_a_quick_message_that_says_where_it_goes_is_taken(
    responder: _Responder, how: str
) -> None:
    import time

    flow = _ask(responder, "Fruit", "Metal")
    other = _ask(responder, "Delete", rid=RID2, session=OTHER_SESSION)
    _shown(5, RID, ago=60)
    _shown(6, RID2, ago=60)
    now = time.monotonic()
    aimed = _reply(6, "❓ Delete?") if how == "reply" else {}

    def tap_other() -> None:
        other.awaiting_text = how == "other"

    await _drive(
        _runner(),
        _typed("Quince", 1, received_at=now - 5),
        tap_other,
        _typed("no", 2, received_at=now - 4.5, **aimed),
    )
    assert flow.answers == {"Fruit?": "Quince"}
    assert responder.asked == [RID2]


@pytest.mark.parametrize("action", ["approve", "deny"])
async def test_1818_approve_or_deny_on_a_question_is_an_answer_too(
    responder: _Responder, action: str
) -> None:
    """Claude's question without options has the approval buttons."""
    _ask(responder, "Name")
    questions._ASK_QUESTION_FLOWS.clear()
    _ask(responder, "Delete", rid=RID2, session=OTHER_SESSION)
    questions.note_answer_tap("claude_control", f"{action}:{RID}", 123, 100.0)
    questions.note_answer_tap("ia", f"{action}:cx_an_approval", 123, 200.0)
    assert [at for at, *_ in questions._ANSWERS] == [100.0]


@pytest.mark.parametrize("engine", ["codex", "antigravity", "claude"])
@pytest.mark.parametrize("drawn", ["whole", "cut", "first line", "another run's card"])
@pytest.mark.parametrize("as_reply", [False, True], ids=["plain", "reply"])
async def test_1818_a_question_behind_an_approval_can_be_answered(
    responder: _Responder, engine: str, drawn: str, as_reply: bool
) -> None:
    """Live, Antigravity: it had been on the card for 10 s, without buttons,
    and "green" was refused for a minute."""
    import time

    from tests.test_waiting_request_card import (
        _agy_card,
        _claude_card,
        _codex_card,
        _question,
        _render,
    )
    from untether.telegram import tap_guard

    make = {"codex": _codex_card, "antigravity": _agy_card}.get(engine)
    long = "echo " + "x" * 3300 if drawn in ("cut", "first line") else "make all"
    approval = (
        make("cx_approval", long) if make else _claude_card("cx_approval", command=long)
    )
    text = "Which colour? " + "It matters. " * (250 if drawn == "cut" else 40) + "QEND"
    if drawn == "first line":
        text = "Which colour?\n" + "It matters. " * 250 + "QEND"
    flow = _ask(responder, "Colour")
    flow.questions[0]["question"] = text
    flow.asked_at = time.monotonic() - 12
    session = OTHER_SESSION if drawn == "another run's card" else SESSION
    registry._REQUEST_TO_SESSION["cx_approval"] = f"codex:{session}"
    try:
        card = _render([approval, _question(RID, text)])
        assert ("QEND" in card.text) == (drawn not in ("cut", "first line"))
        assert ("Which colour?" in card.text) == (drawn != "cut")
        markup = card.extra["reply_markup"]
        assert "cx_approval" in str(markup) and RID not in str(markup)
        tap_guard.note_buttons_sent(123, 5, markup, text=card.text)
    finally:
        registry._REQUEST_TO_SESSION.pop("cx_approval")
    at = tap_guard.first_shown(RID, 0)
    assert (at is not None) == (drawn == "whole")
    # Without its context line: that project isn't in this test's config.
    message = _reply(5, card.text.replace("dir: proj", "")) if as_reply else {}
    if at is not None:
        # The same 2 s as for a question with its buttons, from this edit on.
        await _drive(_runner(), _typed("gre", 1, received_at=at + 1, **message))
        assert responder.asked == []
    # 2 s after "gre", however quick that was.
    later = max(time.monotonic(), (at or 0) + 1) + 2.1
    await _drive(_runner(), _typed("green", 2, received_at=later, **message))
    assert responder.asked == ([RID] if drawn == "whole" else [])


@pytest.mark.parametrize("where", [{}, _TOPIC], ids=["chat", "topic"])
@pytest.mark.parametrize("asks", ["options", "series", "no options"])
@pytest.mark.parametrize("route", ["plain", "names the session"])
async def test_1865_a_refused_message_restarts_the_hold(
    responder: _Responder, route: str, asks: str, where: dict[str, Any]
) -> None:
    """Live: "larch" was refused 2 s after the question came up, and "or maple",
    0.6 s later, answered it."""
    import time

    names = ("Tree", "Metal") if asks == "series" else ("Tree",)
    flow = _ask(responder, *names, thread=where.get("thread_id"))
    if asks == "no options":  # Claude's: no flow, only the request
        questions._ASK_QUESTION_FLOWS.pop(RID)
    now = time.monotonic()
    _shown(5, RID, ago=20)
    how = where | (_reply_to(SESSION) if route != "plain" else {})
    runner = _runner()

    def nothing_answered() -> None:
        assert responder.asked == [] and flow.answers == {} and _open(RID)

    transport = await _drive(
        runner,
        _typed("larch", 1, received_at=now - 18.1, **how),
        _typed("or maple", 2, received_at=now - 17.5, **how),
        _typed("no, oak", 3, received_at=now - 15.6, **how),
        nothing_answered,
        # Two seconds after the last refused one, it is an answer.
        _typed("yes", 4, received_at=now - 13.5, **how),
    )
    assert sum("That's a new question" in t for t in _texts(transport)) == 3
    assert runner.calls == []
    if asks == "series":
        assert flow.answers == {"Tree?": "yes"} and _open(RID)
    else:
        assert responder.asked == [RID]


@pytest.mark.parametrize("how", ["card", "other"])
async def test_1865_an_aimed_answer_does_not_wait_after_a_refusal(
    responder: _Responder, how: str
) -> None:
    """A reply to the question's own card, or text after a tap on Other."""
    import time

    flow = _ask(responder, "Tree")
    now = time.monotonic()
    _shown(5, RID, ago=20)

    def tap_other() -> None:
        assert responder.asked == []
        flow.awaiting_text = how == "other"

    transport = await _drive(
        _runner(),
        _typed("larch", 1, received_at=now - 18.1),
        tap_other,
        _typed(
            "maple",
            2,
            received_at=now - 17.5,
            **(_reply(5, "❓ Tree?") if how == "card" else {}),
        ),
    )
    assert sum("That's a new question" in t for t in _texts(transport)) == 1
    assert responder.asked == [RID]


def _finished(status: str, answer: str = "Saturn", part: int = 0) -> str:
    """A finished run's message as the chat shows it, with no resume line."""
    from untether.telegram.bridge import TelegramPresenter

    tracker = ProgressTracker(engine="codex")
    presenter = TelegramPresenter(message_overflow="split")
    if status in ("done", "error"):
        final = presenter.render_final(
            tracker.snapshot(), elapsed_s=65, status=status, answer=answer
        )
    else:
        final = presenter.render_progress(
            tracker.snapshot(), elapsed_s=5, label=f"`{status}`"
        )
    return [final, *final.extra.get("followups", [])][part].text


@pytest.mark.parametrize("other", [False, True], ids=["plain", "after-other"])
@pytest.mark.parametrize("asked_before", [False, True])
@pytest.mark.parametrize(
    "replied",
    [
        _finished("done"),
        _finished("done", "word\n\n" * 1500, part=1),
        _finished("error"),
        _finished("cancelled"),
        _finished("stopped: time limit"),
    ],
    ids=["final", "second part", "error", "cancelled", "time limit"],
)
async def test_1868_a_reply_to_a_finished_message_is_a_new_prompt(
    responder: _Responder, replied: str, asked_before: bool, other: bool
) -> None:
    """``show_resume_line = false``: Codex's answer is out, Claude is asking."""
    flow = _ask(responder, "Gem")
    flow.awaiting_text = other
    _shown(5, RID, ago=60)
    if asked_before:  # the finished run's card had a question of its own once
        _on_card(6, RID2, for_s=90)
        _close_card(6)
    runner = _runner()

    def hide(cfg: Any) -> None:
        cfg.show_resume_line = False

    prompt = _typed("Which planet did I say?", 1, **_reply(6, replied))
    transport = await _drive(runner, prompt, setup=hide)
    assert responder.asked == [] and flow.answers == {} and _open(RID)
    assert not any("Answered" in t for t in _texts(transport))
    (call,) = runner.calls
    assert "Which planet did I say?" in call[0]


@pytest.mark.parametrize(
    "replied",
    [
        "working · codex · 5s",  # still going, but not known here
        "done and dusted",
        "error · build · 2 failures",
        "done · tests · 5 of 7",
        "Pick one, please",
    ],
)
async def test_1868_a_reply_to_a_message_that_may_be_the_question_still_answers(
    responder: _Responder, replied: str
) -> None:
    _ask(responder, "Gem")
    _shown(5, RID, ago=60)
    await _drive(_runner(), _typed("opal", 1, **_reply(6, replied)))
    assert responder.asked == [RID]
