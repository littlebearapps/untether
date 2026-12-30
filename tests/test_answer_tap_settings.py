"""#1922, #1924: a tapped answer that starts a new Codex run waits for the
settings commands on their way, as a typed one does, and says so if they take
too long."""

from __future__ import annotations

import threading
from collections.abc import AsyncIterator
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

import untether.telegram.loop as telegram_loop
from tests import test_plan_auto_switch as _pas
from tests.telegram_fakes import FakeBot, FakeTransport
from tests.test_new_drops_queue import _msg, _wait_for
from tests.test_plan_auto_switch import _SlowSwitch
from tests.test_plan_card_order import CHAT, CONV, _tap
from tests.test_telegram_bridge import make_cfg
from untether import arrival_mode, loop_scheduler
from untether.config import ConfigError
from untether.context import RunContext
from untether.interactive import questions
from untether.interactive.questions import AskQuestionState
from untether.model import ResumeToken
from untether.runner_bridge import RunningTask
from untether.runners.run_options import EngineRunOptions, apply_run_options
from untether.scheduler import ThreadJob, ThreadScheduler
from untether.telegram import (
    approval_originator,
    at_scheduler,
    settings_barrier,
    steer,
)
from untether.telegram.approval_originator import (
    NOT_APPROVER_TEXT,
    NOT_ORIGINATOR_TEXT,
)
from untether.telegram.commands import dispatch
from untether.telegram.commands.antigravity_plan import AntigravityPlanCommand
from untether.telegram.commands.ask_question import AskQuestionCommand
from untether.telegram.commands.cancel import handle_cancel
from untether.telegram.commands.dispatch import SETTINGS_FIRST_TOAST
from untether.transport import MessageRef
from untether.transport_runtime import TransportRuntime
from untether.utils import antigravity_plan as plan_mod
from untether.utils.paths import (
    reset_run_channel_id,
    reset_run_context,
    set_run_channel_id,
    set_run_context,
)

pytestmark = pytest.mark.anyio

codex = _pas.codex
_fresh = _pas._fresh
REFUSED = "is still being handled, so your answer wasn't sent"


def _question(context: RunContext | None = None) -> Any:
    card = plan_mod.register(
        engine="codex",
        conversation_id=CONV,
        name="Which colour?",
        channel_id=CHAT,
        thread_id=None,
        context=context,
        cwd=None,
        originator=CHAT,
    )
    card.extra["options"] = ["red", "blue"]
    return card


@pytest.fixture
def answered(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str | None, bool | None]]:
    """The replies to taps."""
    seen: list[tuple[str | None, bool | None]] = []

    async def answer(
        self: Any, _query: str, text: str | None = None, show_alert: bool | None = None
    ) -> bool:
        seen.append((text, show_alert))
        return True

    monkeypatch.setattr(FakeBot, "answer_callback_query", answer)
    return seen


@pytest.mark.parametrize("command", ["/planmode on", "/model set gpt-x"])
async def test_1922_the_answer_runs_with_the_new_settings(
    codex: Any, monkeypatch: pytest.MonkeyPatch, answered: Any, command: str
) -> None:
    """The report: Full auto wrote its file, 0.5 to 3.8 s before Safe was saved."""

    async def script() -> AsyncIterator[Any]:
        await codex.set_mode(None)
        card = _question()
        switch = _SlowSwitch(monkeypatch)
        yield _msg(command, 11)
        await switch.arrived.wait()
        yield _tap(card, "a0")
        await anyio.sleep(0.1)
        assert codex.runner.ran == []
        assert card.status == "pending"  # nothing is decided before
        switch.release.set()
        await _wait_for(lambda: codex.runner.ran)

    await codex.drive(script)
    mode = "plan" if "planmode" in command else None
    assert codex.runner.ran == [("red", mode)]


async def test_1922_an_answer_with_nothing_on_its_way_does_not_wait(
    codex: Any, answered: Any
) -> None:
    async def script() -> AsyncIterator[Any]:
        await codex.set_mode("safe")
        yield _tap(_question(), "a1")
        await _wait_for(lambda: codex.runner.ran)

    await codex.drive(script)
    assert codex.runner.ran == [("blue", "safe")]
    assert answered == [("Sending your answer…", None)]


async def test_1922_a_tap_in_safe_never_runs_looser(
    codex: Any, monkeypatch: pytest.MonkeyPatch, answered: Any
) -> None:
    """As for a typed answer (#1869): switched after the tap, while it waits."""

    async def script() -> AsyncIterator[Any]:
        await codex.set_mode("safe")
        switch = _SlowSwitch(monkeypatch)
        yield _msg("/model set gpt-x", 11)
        await switch.arrived.wait()
        yield _tap(_question(), "a0")
        await codex.set_mode("review")
        switch.release.set()
        await _wait_for(lambda: codex.runner.ran)

    await codex.drive(script)
    assert codex.runner.ran == [("red", "safe")]


@pytest.mark.parametrize(
    ("chat", "runs_in"), [("plan", "ask"), ("safe", "safe"), (None, "ask")]
)
async def test_1922_a_question_of_an_approved_plans_run(
    codex: Any, answered: Any, chat: str | None, runs_in: str
) -> None:
    """That run has a mode of its own, Ask me, which the answer keeps unless the
    chat has become stricter."""

    async def script() -> AsyncIterator[Any]:
        await codex.set_mode(chat)
        yield _tap(_question(RunContext(permission_mode="ask")), "a0")
        await _wait_for(lambda: codex.runner.ran)

    await codex.drive(script)
    assert codex.runner.ran == [("red", runs_in)]


@pytest.mark.parametrize(
    ("tapped_in", "then", "runs_in"),
    [
        ("plan", "safe", "safe"),
        ("plan", "ask-writes", "plan"),  # as a typed answer sent in plan mode
        ("plan", "plan-auto", "ask"),  # planning still: the plan is approved
        ("plan", None, "ask"),
        (None, "plan", "plan"),
        (None, "safe", "safe"),
        (None, None, "ask"),
        ("safe", None, "safe"),
    ],
)
async def test_1922_a_switch_while_a_plan_runs_answer_is_queued(
    codex: Any, answered: Any, tapped_in: str | None, then: str | None, runs_in: str
) -> None:
    """The answer keeps the approved plan's Ask me only while the chat isn't
    switched to a stricter mode, also after the tap."""

    async def script() -> AsyncIterator[Any]:
        yield _msg("plan it", 11)
        await _wait_for(lambda: codex.runner.ran)
        await codex.set_mode(tapped_in)
        card = _question(RunContext(permission_mode="ask"))
        yield _tap(card, "a0")
        await _wait_for(lambda: card.status == plan_mod.ANSWER)
        await codex.set_mode(then)
        codex.runner.turn.set()
        await _wait_for(lambda: len(codex.runner.ran) == 2)

    await codex.drive(script)
    assert codex.runner.ran[1:] == [("red", runs_in)]


@pytest.mark.parametrize(
    ("context", "now", "expected"),
    [
        (RunContext(permission_mode="ask"), "safe", "safe"),
        (RunContext(permission_mode="ask"), "ask-writes", "plan"),  # as typed
        (RunContext(permission_mode="ask"), "plan", None),
        (RunContext(permission_mode="ask"), None, None),
        (RunContext(permission_mode="ask", trigger_source="cron:c"), "safe", None),
        (RunContext(permission_mode="ask", approved_plan="by-hand"), "safe", None),
    ],
)
async def test_1922_a_switch_while_that_answer_starts(
    codex: Any, context: RunContext, now: str | None, expected: str | None
) -> None:
    """The last look before the launch (#1915): not at a trigger's mode, nor at
    a plan a person approved."""
    seen: list[Any] = []

    async def script() -> AsyncIterator[Any]:
        await codex.set_mode(now)
        own = EngineRunOptions(permission_mode="ask", trigger_permission_mode="ask")
        channel, run = set_run_channel_id(CHAT), set_run_context(context)
        try:
            with apply_run_options(own):
                await arrival_mode.check_start("codex")
        except arrival_mode.StricterMode as change:
            seen.append(change.options)
        finally:
            reset_run_context(run)
            reset_run_channel_id(channel)
        return
        yield

    await codex.drive(script)
    assert seen == ([EngineRunOptions(permission_mode=expected)] if expected else [])


@pytest.mark.parametrize("second", ["same person", "not an approver"])
@pytest.mark.parametrize("window", ["queued", "waiting"])
async def test_1922_a_second_tap_never_loosens_the_first(
    codex: Any,
    monkeypatch: pytest.MonkeyPatch,
    answered: Any,
    window: str,
    second: str,
) -> None:
    async def script() -> AsyncIterator[Any]:
        yield _msg("plan it", 11)
        await _wait_for(lambda: codex.runner.ran)
        await codex.set_mode("safe")
        card = _question()
        switch = _SlowSwitch(monkeypatch)
        if window == "waiting":
            yield _msg("/model set gpt-x", 12)
            await switch.arrived.wait()
        yield _tap(card, "a0")
        await anyio.sleep(0.05)
        await codex.set_mode("review")
        again = _tap(card, "a1", 2)
        yield again if second == "same person" else replace(again, sender_id=99)
        await anyio.sleep(0.05)
        switch.release.set()
        await _wait_for(lambda: card.status == plan_mod.ANSWER)
        codex.runner.turn.set()
        await _wait_for(lambda: len(codex.runner.ran) == 2)

    await codex.drive(script, approver_user_ids=(CHAT,))
    assert codex.runner.ran[1:] == [("red", "safe")]
    assert not [key for key in arrival_mode._RECORDS if key[1] < 0]


async def test_1922_an_answer_to_a_scheduled_prompts_question(
    codex: Any, answered: Any
) -> None:
    """``/at``: the answer is a person's, held to the mode it was tapped in."""

    async def script() -> AsyncIterator[Any]:
        yield _msg("plan it", 11)
        await _wait_for(lambda: codex.runner.ran)
        await codex.set_mode("safe")
        card = _question(RunContext(trigger_source="at:t1", run_id="r"))
        yield _tap(card, "a0")
        await _wait_for(lambda: card.status == plan_mod.ANSWER)
        await codex.set_mode("review")
        codex.runner.turn.set()
        await _wait_for(lambda: len(codex.runner.ran) == 2)

    await codex.drive(script)
    assert codex.runner.ran[1:] == [("red", "safe")]


@pytest.mark.parametrize("modes", [("review", "safe"), ("safe", "review")])
async def test_1922_the_tap_that_gets_the_card_counts(
    codex: Any, monkeypatch: pytest.MonkeyPatch, modes: tuple[str, str]
) -> None:
    """The first tap has the card and gives it back; the second takes it."""
    replying, go_on = [anyio.Event(), anyio.Event()], [anyio.Event(), anyio.Event()]

    async def answer(_self: Any, query: str, *_: Any, **__: Any) -> bool:
        n = int(query.removeprefix("q-")) - 1
        replying[n].set()
        await go_on[n].wait()
        if n == 0:
            raise RuntimeError("lost")
        return True

    monkeypatch.setattr(FakeBot, "answer_callback_query", answer)

    async def script() -> AsyncIterator[Any]:
        card = _question()
        await codex.set_mode(modes[0])
        yield _tap(card, "a0", 1)
        await replying[0].wait()
        await codex.set_mode(modes[1])
        yield _tap(card, "a1", 2)
        await replying[1].wait()
        plan_mod.release("q-1")
        go_on[1].set()
        await _wait_for(lambda: codex.runner.ran)

    await codex.drive(script)
    assert codex.runner.ran == [("blue", modes[1])]


@pytest.mark.parametrize("got", ["queued", "a turn"])
async def test_1922_an_answer_that_a_message_overtook_is_not_sent(
    codex: Any, busy: Any, monkeypatch: pytest.MonkeyPatch, got: str
) -> None:
    """Telegram's reply to the tap took long; the old answer ran behind the
    newer message's turn."""
    replying, go_on = anyio.Event(), anyio.Event()

    async def answer(_self: Any, *_: Any, **__: Any) -> bool:
        replying.set()
        await go_on.wait()
        return True

    monkeypatch.setattr(FakeBot, "answer_callback_query", answer)

    async def script() -> AsyncIterator[Any]:
        card = _question()
        cards.append(card)
        if got == "queued":
            await busy.begin()
        yield _tap(card, "a0")
        await replying.wait()
        yield _msg("make it green", 12)
        await anyio.sleep(0.2)
        go_on.set()
        await _wait_for(lambda: any("wasn't sent" in t for t in _pas._texts(transport)))
        busy.over.set()
        await _wait_for(lambda: codex.runner.ran)

    transport = FakeTransport()
    cards: list[Any] = []
    await codex.drive(script, transport=transport)
    assert [text for text, _ in codex.runner.ran] == ["make it green"]
    assert plan_mod.claim(cards[0].request_id, CHAT, "later")[0] == "closed"
    if got == "a turn":
        assert "No longer current" in transport.edit_calls[-1]["message"].text


async def test_1922_a_message_right_behind_the_tap_leaves_the_answer_first(
    codex: Any, answered: Any
) -> None:
    async def script() -> AsyncIterator[Any]:
        yield _tap(_question(), "a0")
        await _wait_for(lambda: answered)
        yield _msg("and make it big", 12)
        await _wait_for(lambda: len(codex.runner.ran) == 2)

    await codex.drive(script)
    assert [text for text, _ in codex.runner.ran] == ["red", "and make it big"]


async def test_1922_an_expired_question_loses_its_buttons_beside_a_switch(
    codex: Any, monkeypatch: pytest.MonkeyPatch, answered: Any
) -> None:
    async def script() -> AsyncIterator[Any]:
        card = _question()
        plan_mod._PENDING.clear()  # a restart
        switch = _SlowSwitch(monkeypatch)
        yield _msg("/model set gpt-x", 11)
        await switch.arrived.wait()
        yield _tap(card, "a0")
        await anyio.sleep(0.05)
        switch.release.set()
        await _wait_for(lambda: transport.edit_calls)

    transport = FakeTransport()
    await codex.drive(script, transport=transport)
    (edit,) = transport.edit_calls
    assert "has expired" in edit["message"].text
    assert edit["message"].extra["reply_markup"] == {"inline_keyboard": []}
    assert codex.runner.ran == []


@pytest.mark.parametrize("second", ["opt:1", "other"])
async def test_1922_the_first_of_two_taps_on_a_question_counts(
    monkeypatch: pytest.MonkeyPatch, second: str
) -> None:
    """Claude and the like: Telegram's reply to the first tap was slower, so both
    said "Selected" and the second one's answer was sent."""
    said: dict[str, str | None] = {}
    slow = anyio.Event()

    async def answer(_self: Any, query: str, text: str | None = None, **_: Any) -> bool:
        said[query] = text
        if query == "q-1":
            await slow.wait()
        return True

    monkeypatch.setattr(FakeBot, "answer_callback_query", answer)
    options = [{"label": "red"}, {"label": "blue"}]
    flow = AskQuestionState(
        "r-1", CHAT, [{"question": "A?", "options": options}, {"question": "B?"}]
    )
    monkeypatch.setitem(questions._ASK_QUESTION_FLOWS, "r-1", flow)
    cfg = make_cfg(FakeTransport())

    async def tap(args: str, n: int) -> None:
        data = replace(_tap(_question(), "a0", n), data=f"aq:{args}")
        await dispatch._dispatch_callback(
            cfg, data, "aq", args, None, {}, None, None, True, None, f"q-{n}"
        )  # type: ignore[arg-type]

    async with anyio.create_task_group() as tg:
        tg.start_soon(tap, "opt:0:q0:r-1", 1)
        await anyio.sleep(0.01)
        await tap(f"{second}:q0:r-1", 2)
        assert flow.answers == {} and not flow.awaiting_text
        slow.set()
    assert flow.answers == {"A?": "red"}
    assert said == {"q-1": "Selected", "q-2": "Already answered"}


def test_1922_a_tap_that_failed_leaves_the_question_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from untether.telegram.commands.ask_question import BACKEND

    options = [{"label": "red"}, {"label": "blue"}]
    flow = AskQuestionState("r-1", CHAT, [{"question": "A?", "options": options}] * 2)
    monkeypatch.setitem(questions._ASK_QUESTION_FLOWS, "r-1", flow)
    toast = partial(BACKEND.early_answer_toast, "opt:0:q0:r-1", channel_id=CHAT)
    assert toast(claim_owner="q-1") == toast(claim_owner="q-1") == "Selected"
    assert toast(claim_owner="q-2") == "Already answered"
    BACKEND.release_early_claim("q-1")
    assert toast(claim_owner="q-2") == "Selected"
    BACKEND.release_early_claim("q-2")


async def test_1922_a_refused_tap_holds_no_later_one(codex: Any, answered: Any) -> None:
    async def script() -> AsyncIterator[Any]:
        await codex.set_mode("safe")
        card = _question()
        yield replace(_tap(card, "a0"), sender_id=99)
        await _wait_for(lambda: answered)
        await codex.set_mode("review")
        yield _tap(card, "a1", 2)
        await _wait_for(lambda: codex.runner.ran)

    await codex.drive(script, approver_user_ids=(CHAT,))
    assert codex.runner.ran == [("blue", "review")]


async def test_1922_a_switch_in_the_same_batch_comes_after_the_tap(
    codex: Any, answered: Any
) -> None:
    async def script() -> AsyncIterator[Any]:
        await codex.set_mode("plan")
        yield _tap(_question(), "a0")
        yield _msg("/planmode off", 12)
        await _wait_for(lambda: codex.runner.ran)

    await codex.drive(script)
    assert codex.runner.ran == [("red", "plan")]


async def test_1922_a_switch_sent_before_the_tap_counts(
    codex: Any, monkeypatch: pytest.MonkeyPatch, answered: Any
) -> None:
    """Also a looser one that lands while the tap waits for it."""

    async def script() -> AsyncIterator[Any]:
        await codex.set_mode("plan")
        switch = _SlowSwitch(monkeypatch)
        yield _msg("/planmode off", 11)
        await switch.arrived.wait()
        yield _tap(_question(), "a0")
        await anyio.sleep(0.05)
        switch.release.set()
        await _wait_for(lambda: codex.runner.ran)

    await codex.drive(script)
    assert codex.runner.ran == [("red", None)]


@pytest.mark.parametrize("window", ["waiting", "claimed", "queueing"])
@pytest.mark.parametrize("stop", ["/cancel", "/cancel to the card", "/new"])
async def test_1922_a_stop_drops_the_answer_and_says_so(
    codex: Any,
    monkeypatch: pytest.MonkeyPatch,
    answered: Any,
    stop: str,
    window: str,
) -> None:
    """`/cancel` said "nothing running", then the answer went out; `/new` between
    the claim and the queue let it into the old conversation."""
    cards: list[Any] = []

    async def script() -> AsyncIterator[Any]:
        card = _question()
        cards.append(card)
        switch = _SlowSwitch(monkeypatch)
        looking, go_on = threading.Event(), threading.Event()
        queueing, queue = anyio.Event(), anyio.Event()
        enqueue = ThreadScheduler.enqueue

        async def busy(self: Any, job: Any) -> None:
            queueing.set()
            await queue.wait()  # for the scheduler's lock
            await enqueue(self, job)

        if window == "waiting":
            yield _msg("/model set gpt-x", 11)
            await switch.arrived.wait()
        elif window == "queueing":
            monkeypatch.setattr(ThreadScheduler, "enqueue", busy)
        else:
            card.cwd = "/proj"

            def slow(*_: Any) -> Path:
                looking.set()
                go_on.wait(5)
                return Path("/proj")

            monkeypatch.setattr(TransportRuntime, "resolve_run_cwd", slow)
        yield _tap(card, "a0")
        if window == "claimed":
            await _wait_for(looking.is_set)
            assert card.status == "claimed"
        elif window == "queueing":
            await queueing.wait()
        else:
            await anyio.sleep(0.05)
        text, *to_card = stop.split(" ", 1)
        yield replace(_msg(text, 12), reply_to_message_id=900 if to_card else None)
        await anyio.sleep(0.1)
        go_on.set()
        queue.set()
        switch.release.set()
        await anyio.sleep(0.3)

    transport = await codex.drive(script)
    texts = [c["message"].text for c in transport.send_calls]
    assert codex.runner.ran == []
    (_,) = [t for t in texts if "Dropped " in t]
    assert not any("nothing" in t for t in texts)
    if window == "queueing":  # it was answered; the card says it's over
        assert "No longer current" in transport.edit_calls[-1]["message"].text
        return
    # After /cancel it can be tapped again; /new closed it.
    status = plan_mod.claim(cards[0].request_id, CHAT, "later")[0]
    assert status == ("closed" if stop == "/new" else "ok")


@pytest.fixture
def busy(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The question's session works until ``over`` is set, for another chat."""
    made: list[ThreadScheduler] = []
    init = ThreadScheduler.__init__

    def noting(self: Any, **kwargs: Any) -> None:
        init(self, **kwargs)
        made.append(self)

    monkeypatch.setattr(ThreadScheduler, "__init__", noting)
    over = anyio.Event()

    async def begin() -> None:
        await made[0].note_thread_known(ResumeToken("codex", CONV), over)

    return SimpleNamespace(begin=begin, over=over)


@pytest.mark.parametrize("stop", [None, "/cancel", "/cancel to the card", "/new"])
async def test_1922_a_stop_reaches_an_answer_that_is_queued(
    codex: Any, busy: Any, answered: Any, stop: str | None
) -> None:
    """The tap was long over: `/cancel` said "nothing is currently running for
    that message", and the answer ran once its session was free."""

    async def script() -> AsyncIterator[Any]:
        await busy.begin()
        card = _question()
        cards.append(card)
        plan_mod.note_card_message(card.request_id, 900)
        yield _tap(card, "a0")
        await _wait_for(lambda: transport.edit_calls)  # "Sent to Codex"
        await anyio.sleep(0.05)
        if stop is not None:
            text, *to_card = stop.split(" ", 1)
            yield replace(_msg(text, 12), reply_to_message_id=900 if to_card else None)
            await anyio.sleep(0.1)
            texts.extend(c["message"].text for c in transport.send_calls)
        busy.over.set()
        await anyio.sleep(0.1)

    transport = FakeTransport()
    texts: list[str] = []
    cards: list[Any] = []
    await codex.drive(script, transport=transport)
    if stop is None:
        assert codex.runner.ran == [("red", "plan-auto")]
        assert "Sent to Codex: red" in transport.edit_calls[0]["message"].text
        return
    assert codex.runner.ran == []
    (_,) = [t for t in texts if "Dropped " in t]  # said at once
    assert not any("nothing" in t for t in texts)
    assert "No longer current" in transport.edit_calls[-1]["message"].text
    assert plan_mod.claim(cards[0].request_id, CHAT, "late double tap")[0] == "closed"


@pytest.mark.parametrize("to_card", [False, True])
async def test_1922_cancel_beside_a_run_that_is_stopping(to_card: bool) -> None:
    ran: list[Any] = []

    async def run_job(job: Any) -> None:
        ran.append(job)

    async def nothing(*_: Any, **__: Any) -> None: ...

    transport, over = FakeTransport(), anyio.Event()
    stopping = RunningTask()
    stopping.cancel_requested.set()
    token, card = ResumeToken("codex", CONV), MessageRef(CHAT, 900)
    async with anyio.create_task_group() as tg:
        scheduler = ThreadScheduler(task_group=tg, run_job=run_job)
        await scheduler.note_thread_known(token, over)
        await scheduler.enqueue_resume(CHAT, 900, "red", token, answers=card)
        await anyio.sleep(0.01)
        await handle_cancel(
            make_cfg(transport),
            replace(_msg("/cancel", 12), reply_to_message_id=900 if to_card else None),
            {MessageRef(CHAT, 5): stopping},
            scheduler,
        )
        over.set()
    assert ran == []
    (said,) = transport.send_calls
    assert "Dropped the answer" in said["message"].text


@pytest.mark.parametrize("written", [True, False])
async def test_1922_cancel_while_the_answer_is_written_to_its_session(
    written: bool,
) -> None:
    """If the write fails, it isn't sent in a run of its own after all."""
    ran: list[Any] = []
    writing, go_on, offered = anyio.Event(), anyio.Event(), []

    async def run_job(job: Any) -> None:
        ran.append(job)

    async def inject(job: Any, *, cancel: Any) -> bool:
        offered.append(cancel.claim())
        writing.set()
        await go_on.wait()
        return written

    async with anyio.create_task_group() as tg:
        scheduler = ThreadScheduler(task_group=tg, run_job=run_job, inject_job=inject)
        token, card = ResumeToken("codex", CONV), MessageRef(CHAT, 900)
        await scheduler.enqueue_resume(CHAT, 900, "red", token, answers=card)
        await writing.wait()
        msg = replace(_msg("/cancel", 12), reply_to_message_id=900)
        await handle_cancel(make_cfg(FakeTransport()), msg, {}, scheduler)
        go_on.set()
    assert ran == [] and offered == [True]
    assert scheduler.queued_for_chat(CHAT) == []


@pytest.mark.parametrize("gone", ["stopping", "answered"])
async def test_1924_a_question_that_ends_during_the_wait(
    monkeypatch: pytest.MonkeyPatch, answered: Any, gone: str
) -> None:
    """The tap's toast has gone out already, so a message says it."""
    over = False
    flow = SimpleNamespace(steer_uuid="u", request_id="r", current_index=0)
    monkeypatch.setattr(dispatch, "ask_flow_for_callback", lambda *_: flow)
    monkeypatch.setattr(
        AskQuestionCommand,
        "early_answer_toast",
        staticmethod(
            lambda *_, **__: (
                "Selected"
                if not over
                else "No longer needed"
                if gone == "stopping"
                else "Already answered"
            )
        ),
    )
    handled: list[Any] = []

    async def handle(_self: Any, ctx: Any) -> None:
        handled.append(ctx)

    monkeypatch.setattr(AskQuestionCommand, "handle", handle)
    transport = FakeTransport()
    cfg = make_cfg(transport)
    for end in (True, False):
        over = False
        routed = settings_barrier.announce(CHAT, 5, "planmode", "on")
        tap = replace(_tap(_question()), data="aq:opt:0")
        async with anyio.create_task_group() as tg:
            tg.start_soon(
                partial(
                    dispatch._dispatch_callback,
                    cfg,
                    tap,
                    "aq",
                    "opt:0",
                    77,
                    {},
                    None,  # type: ignore[arg-type]
                    None,
                    True,
                    None,
                    "q-1",
                )
            )
            await anyio.sleep(0.01)
            over = end
            routed()
        if end:
            (said,) = transport.send_calls
            assert "Your answer wasn't sent" in said["message"].text
            assert said["options"].thread_id == 77
            assert handled == []
    assert len(transport.send_calls) == 1 and len(handled) == 1


def test_1922_two_taps_on_one_menu_are_both_waited_for() -> None:
    """Safe, then Back: they share the menu's message id."""
    safe = settings_barrier.announce(CHAT, 700, "config", "pm:safe")
    back = settings_barrier.announce(CHAT, 700, "config", "")
    back()
    assert settings_barrier.pending_before(CHAT, 701)
    safe()
    assert not settings_barrier.pending_before(CHAT, 701)


async def test_1922_a_stuck_command_refuses_the_answer(
    codex: Any, monkeypatch: pytest.MonkeyPatch, answered: Any
) -> None:
    monkeypatch.setattr(settings_barrier, "WAIT_S", 0.1)
    card: list[Any] = []

    async def script() -> AsyncIterator[Any]:
        card.append(_question())
        switch = _SlowSwitch(monkeypatch)
        yield _msg("/planmode on", 11)
        await switch.arrived.wait()
        yield _tap(card[0], "a0")
        yield _tap(card[0], "a1", 3)  # impatient: told once
        await anyio.sleep(0.4)
        assert codex.runner.ran == []
        switch.release.set()
        await anyio.sleep(0.1)
        yield _tap(card[0], "a0", 2)  # the card still works
        await _wait_for(lambda: codex.runner.ran)

    transport = await codex.drive(script)
    assert codex.runner.ran == [("red", "plan")]
    # #1924: each tap is answered while Telegram still takes it, and the
    # refusal is a message under the card.
    first = (SETTINGS_FIRST_TOAST, None)
    assert answered == [first, first, ("Sending your answer…", None)]
    (said,) = [c for c in transport.send_calls if REFUSED in c["message"].text]
    assert said["options"].reply_to.message_id == 900


@pytest.mark.parametrize("landed", [True, False])
async def test_1924_a_waiting_question_in_a_topic(
    monkeypatch: pytest.MonkeyPatch, answered: Any, landed: bool
) -> None:
    """The same for a question whose answer goes into the working turn."""
    monkeypatch.setattr(settings_barrier, "WAIT_S", 0.05)
    monkeypatch.setattr(
        dispatch,
        "ask_flow_for_callback",
        lambda *_: SimpleNamespace(steer_uuid="u", request_id="r"),
    )
    refusals = [] if landed else ["not asked"]
    monkeypatch.setattr(
        "untether.telegram.approval_originator.mode_refusal",
        lambda *_, **__: refusals.append("stricter") or "The mode is stricter now.",
    )
    transport = FakeTransport()
    cfg = make_cfg(transport)
    routed = settings_barrier.announce(CHAT, 5, "planmode", "on")
    tap = replace(_tap(_question()), data="aq:opt:0")
    async with anyio.create_task_group() as tg:
        tg.start_soon(
            partial(
                dispatch._dispatch_callback,
                cfg,
                tap,
                "aq",
                "opt:0",
                77,
                {},
                None,  # type: ignore[arg-type]
                None,
                True,
                None,
                "q-1",
            )
        )
        await anyio.sleep(0.01)
        if landed:
            routed()
    routed()
    (said,) = transport.send_calls
    assert ("stricter now" if landed else REFUSED) in said["message"].text
    assert said["options"].thread_id == 77
    assert answered == [(SETTINGS_FIRST_TOAST, None)]
    assert not dispatch._WAITING_TAPS


@pytest.mark.parametrize("command", ["agy_plan", "aq"])
@pytest.mark.parametrize(
    ("before", "after", "told"),
    [
        (
            {"approver_user_ids": (CHAT, 5)},
            {"approver_user_ids": (5,)},
            NOT_APPROVER_TEXT,
        ),
        ({"allowed_user_ids": (CHAT, 5)}, {"allowed_user_ids": (5,)}, "Not authorised"),
        ({}, {"approval_originator_only": True}, NOT_ORIGINATOR_TEXT),
    ],
    ids=["approver", "allowed", "originator"],
)
async def test_1133_a_sender_who_may_no_longer_answer_after_the_wait(
    monkeypatch: pytest.MonkeyPatch,
    answered: Any,
    command: str,
    before: dict[str, Any],
    after: dict[str, Any],
    told: str,
) -> None:
    """Who may answer is looked at again once the settings commands are done."""
    monkeypatch.setattr(
        dispatch,
        "ask_flow_for_callback",
        lambda *_: SimpleNamespace(steer_uuid="u", request_id="r"),
    )
    handled: list[Any] = []

    async def handle(_self: Any, ctx: Any) -> None:
        handled.append(ctx)

    monkeypatch.setattr(AskQuestionCommand, "handle", handle)
    monkeypatch.setattr(AntigravityPlanCommand, "handle", handle)
    transport = FakeTransport()
    cfg = make_cfg(transport)
    for name, value in before.items():
        setattr(cfg, name, value)
    routed = settings_barrier.announce(CHAT, 5, "planmode", "on")
    card = _question()
    card.originator = 5
    monkeypatch.setattr(
        approval_originator, "ask_flow_for_callback", dispatch.ask_flow_for_callback
    )
    if command == "aq":  # its request is in the registry, a card's isn't
        monkeypatch.setattr(
            approval_originator, "request_originator_mismatch", lambda *_: 5
        )
    tap = _tap(card, "a0")
    args = "opt:0" if command == "aq" else f"a0:{card.request_id}"
    async with anyio.create_task_group() as tg:
        tg.start_soon(
            partial(
                dispatch._dispatch_callback,
                cfg,
                tap,
                command,
                args,
                77,
                {},
                None,  # type: ignore[arg-type]
                None,
                True,
                None,
                "q-1",
            )
        )
        await anyio.sleep(0.01)
        for name, value in after.items():
            setattr(cfg, name, value)
        routed()
    assert handled == [] and card.status == "pending"
    (said,) = transport.send_calls
    assert said["message"].text == told
    assert said["options"].thread_id == 77


class _SlowEdits(FakeTransport):
    """A busy group: no message is edited until ``release``."""

    def __init__(self) -> None:
        super().__init__()
        self.waiting, self.release = anyio.Event(), anyio.Event()

    async def edit(self, **kw: Any) -> Any:
        self.waiting.set()
        await self.release.wait()
        return await super().edit(**kw)


@pytest.fixture
def scheduled(monkeypatch: pytest.MonkeyPatch) -> None:
    """One /at run and one loop, until something stops them."""
    for module in (at_scheduler, loop_scheduler):
        left = [1]
        monkeypatch.setattr(
            module,
            "cancel_pending_for_chat",
            lambda *_, left=left, **__: left.pop() if left else 0,
        )


_ALL_STOPPED = "❌ cancelled 1 pending /at run and 1 active loop."


@pytest.mark.parametrize("taps", ["one", "two", "refused", "moved"])
async def test_1948_cancel_once_the_answer_has_run(
    codex: Any, answered: Any, scheduled: None, taps: str
) -> None:
    """The tap's card was still to be edited: `/cancel` said nothing and left
    the /at and the loop alone."""

    async def script() -> AsyncIterator[Any]:
        card = _question()
        if taps == "refused":
            plan_mod.supersede(CONV)
        elif taps == "moved":
            card.cwd = "/somewhere/else"
        yield _tap(card, "a0")
        if taps == "two":
            yield _tap(card, "a1", n=2)
        await transport.waiting.wait()
        await anyio.sleep(0.1)
        ran = [text for text, _ in codex.runner.ran]
        assert ran == (["red"] if taps in ("one", "two") else [])
        yield _msg("/cancel", 12)
        await anyio.sleep(0.1)
        texts.extend(c["message"].text for c in transport.send_calls)
        transport.release.set()

    transport = _SlowEdits()
    texts: list[str] = []
    await codex.drive(script, transport=transport)
    assert texts.count(_ALL_STOPPED) == 1
    assert not any("Dropped" in c["message"].text for c in transport.send_calls)


async def test_1948_cancel_beside_a_run_that_is_stopping(
    codex: Any, answered: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def beside(cfg: Any, msg: Any, _tasks: Any, *args: Any, **kw: Any) -> None:
        stopping = RunningTask()
        stopping.cancel_requested.set()
        await handle_cancel(cfg, msg, {MessageRef(CHAT, 5): stopping}, *args, **kw)

    async def script() -> AsyncIterator[Any]:
        yield _tap(_question(), "a0")
        await _wait_for(lambda: codex.runner.ran and transport.waiting.is_set())
        await anyio.sleep(0.1)
        yield _msg("/cancel", 12)
        await anyio.sleep(0.1)
        texts.extend(c["message"].text for c in transport.send_calls)
        transport.release.set()

    monkeypatch.setattr(telegram_loop, "handle_cancel", beside)
    transport = _SlowEdits()
    texts: list[str] = []
    await codex.drive(script, transport=transport)
    assert texts[-1] == "already stopping it."


class _SlowReplies(FakeTransport):
    """What is said about message (or card) *about* waits until ``release``."""

    def __init__(self, about: int) -> None:
        super().__init__()
        self.about = about
        self.waiting, self.release = anyio.Event(), anyio.Event()

    async def send(self, *, options: Any = None, **kw: Any) -> Any:
        if options and options.reply_to and options.reply_to.message_id == self.about:
            self.waiting.set()
            await self.release.wait()
        return await super().send(options=options, **kw)


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("and this", steer.STEERED_ACK),
        ("/codex", "Nothing was started"),
        ("/continue @a @b", "multiple @branch"),
        ("late", settings_barrier.NOT_HANDLED),
        ("late tap", REFUSED),
    ],
)
async def test_1948_cancel_once_a_message_was_dealt_with(
    codex: Any,
    answered: Any,
    scheduled: None,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    said: str,
) -> None:
    """The same while the last word on a message that is no longer waiting is
    held up: steered into a turn that is over now, or refused."""

    async def steered(*_: Any, **__: Any) -> str:
        return "steered"

    live = SimpleNamespace(
        supports_steer=True, engine="codex", get=lambda _: live, steer=steered
    )
    monkeypatch.setattr(steer, "steer_backend", lambda _: live)
    monkeypatch.setattr(settings_barrier, "WAIT_S", 0.1)

    async def script() -> AsyncIterator[Any]:
        switch = _SlowSwitch(monkeypatch)
        if text.startswith("late"):
            yield _msg("/planmode on", 11)
            await switch.arrived.wait()
        yield _tap(_question(), "a0") if text == "late tap" else _msg(text, 21)
        with anyio.fail_after(5):
            await transport.waiting.wait()
        yield _msg("/cancel", 22)
        await anyio.sleep(0.1)
        texts.extend(c["message"].text for c in transport.send_calls)
        transport.release.set()
        switch.release.set()

    transport = _SlowReplies(900 if text == "late tap" else 21)
    texts: list[str] = []
    await codex.drive(script, transport=transport, followup_mode="steer")
    assert texts == [_ALL_STOPPED]
    assert codex.runner.ran == []
    (_,) = [c for c in transport.send_calls if said in c["message"].text]


@pytest.mark.parametrize("card_edited", [True, False])
@pytest.mark.parametrize("stop", ["/cancel", "/cancel to the card", "/new"])
async def test_1948_a_stop_while_the_answers_run_is_being_prepared(
    codex: Any,
    monkeypatch: pytest.MonkeyPatch,
    answered: Any,
    stop: str,
    card_edited: bool,
) -> None:
    """Out of the queue and no running task yet."""
    looking, go_on = threading.Event(), threading.Event()

    def slow(*_: Any) -> None:
        looking.set()
        go_on.wait(5)

    async def script() -> AsyncIterator[Any]:
        monkeypatch.setattr(TransportRuntime, "resolve_run_cwd", slow)
        card = _question()
        plan_mod.note_card_message(card.request_id, 900)
        yield _tap(card, "a0")
        await _wait_for(lambda: looking.is_set() and transport.waiting.is_set())
        await anyio.sleep(0.05)
        text, *to_card = stop.split(" ", 1)
        yield replace(_msg(text, 12), reply_to_message_id=900 if to_card else None)
        await anyio.sleep(0.1)
        go_on.set()
        await anyio.sleep(0.1)
        transport.release.set()

    transport = _SlowEdits()
    if card_edited:
        transport.release.set()
    await codex.drive(script, transport=transport)
    assert codex.runner.ran == []
    texts = [c["message"].text for c in transport.send_calls]
    (dropped,) = [t for t in texts if "Dropped " in t]
    command = stop.split(" ", 1)[0]
    assert dropped.startswith(f"🗑️ Dropped the answer you tapped just before {command}:")
    assert not any("nothing" in t for t in texts)
    assert "No longer current" in transport.edit_calls[-1]["message"].text


@pytest.mark.parametrize("session", ["gone", "stopping", "working", "one of two"])
async def test_1948_cancel_while_the_write_of_the_answer_fails(session: str) -> None:
    """Not sent in a run of its own after all, as for a reply to its card."""
    ran: list[Any] = []
    writing, go_on = anyio.Event(), anyio.Event()

    async def run_job(job: Any) -> None:
        ran.append(job)

    async def inject(_job: Any, *, cancel: Any) -> bool:
        assert cancel.claim()
        writing.set()
        await go_on.wait()
        return False

    task = RunningTask()
    if session == "stopping":
        task.cancel_requested.set()
    tasks = {} if session == "gone" else {MessageRef(CHAT, 5): task}
    if session == "one of two":  # /cancel asks which one
        tasks[MessageRef(CHAT, 6)] = RunningTask()
    async with anyio.create_task_group() as tg:
        scheduler = ThreadScheduler(task_group=tg, run_job=run_job, inject_job=inject)
        token, card = ResumeToken("codex", CONV), MessageRef(CHAT, 900)
        await scheduler.enqueue_resume(CHAT, 900, "red", token, answers=card)
        await writing.wait()
        cfg = make_cfg(FakeTransport())
        await handle_cancel(cfg, _msg("/cancel", 12), tasks, scheduler)
        go_on.set()
    assert [job.text for job in ran] == (["red"] if session == "one of two" else [])


@pytest.mark.parametrize("cancelled", [True, False])
async def test_1948_an_answer_is_listed_until_its_run_begins(cancelled: bool) -> None:
    """Without a gap between the queue and the run."""
    began: list[bool] = []

    async def run_job(job: Any) -> None:
        assert scheduler.queued_for_chat(CHAT) == [job]
        if cancelled:
            async with scheduler._lock:  # no wait: the run could begin
                assert await scheduler.cancel_queued(CHAT, 900) is job
        began.append(scheduler.begin(job))
        assert scheduler.queued_for_chat(CHAT) == []

    async with anyio.create_task_group() as tg:
        scheduler = ThreadScheduler(task_group=tg, run_job=run_job)
        token, card = ResumeToken("codex", CONV), MessageRef(CHAT, 900)
        await scheduler.enqueue_resume(CHAT, 900, "red", token, answers=card)
    assert began == [not cancelled]


@pytest.mark.parametrize("refused", ["project", "engine", "budget"])
async def test_1948_cancel_once_the_answers_run_was_refused(
    codex: Any,
    answered: Any,
    scheduled: None,
    monkeypatch: pytest.MonkeyPatch,
    refused: str,
) -> None:
    def broken(*_: Any, **__: Any) -> Any:
        raise ConfigError("no such folder")

    if refused == "project":
        monkeypatch.setattr(TransportRuntime, "resolve_run_cwd", broken)
    elif refused == "engine":
        entry = SimpleNamespace(runner=codex.runner, available=False, issue="gone")
        monkeypatch.setattr(TransportRuntime, "resolve_runner", lambda *_, **__: entry)
    else:
        monkeypatch.setattr("untether.budget_gate.daily_gate", lambda _: (5.0, 4.0))

    async def script() -> AsyncIterator[Any]:
        yield _tap(_question(), "a0")
        with anyio.fail_after(5):
            await transport.waiting.wait()
        yield _msg("/cancel", 22)
        await anyio.sleep(0.1)
        texts.extend(c["message"].text for c in transport.send_calls)
        transport.release.set()

    transport = _SlowReplies(900)
    texts: list[str] = []
    await codex.drive(script, transport=transport)
    assert texts == [_ALL_STOPPED]
    assert codex.runner.ran == []


@pytest.mark.parametrize("first_ran", [False, True])
async def test_1948_the_tap_that_came_second(
    codex: Any, scheduled: None, monkeypatch: pytest.MonkeyPatch, first_ran: bool
) -> None:
    """Telegram is slow to take the replies to two fast taps."""
    go_on = anyio.Event()

    async def answer(_bot: Any, query: str, *_: Any, **__: Any) -> bool:
        if query == "q-2" or not first_ran:
            await go_on.wait()
        return True

    monkeypatch.setattr(FakeBot, "answer_callback_query", answer)

    async def script() -> AsyncIterator[Any]:
        card = _question()
        yield _tap(card, "a0")
        await anyio.sleep(0.1)
        yield _tap(card, "a1", n=2)
        await anyio.sleep(0.1)
        yield _msg("/cancel", 12)
        await anyio.sleep(0.1)
        go_on.set()

    transport = await codex.drive(script)
    texts = [c["message"].text for c in transport.send_calls]
    dropped = [t for t in texts if "Dropped the answer" in t]
    assert (texts.count(_ALL_STOPPED), len(dropped)) == (
        (1, 0) if first_ran else (0, 1)
    )
    assert [text for text, _ in codex.runner.ran] == (["red"] if first_ran else [])


async def test_1948_the_second_tap_beside_a_switch(
    codex: Any, scheduled: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first was refused, and the reply to the second one is slow."""
    monkeypatch.setattr(settings_barrier, "WAIT_S", 0.1)
    go_on = anyio.Event()

    async def answer(_bot: Any, query: str, *_: Any, **__: Any) -> bool:
        if query == "q-2":
            await go_on.wait()
        return True

    monkeypatch.setattr(FakeBot, "answer_callback_query", answer)
    texts: list[str] = []

    async def script() -> AsyncIterator[Any]:
        card, switch = _question(), _SlowSwitch(monkeypatch)
        yield _msg("/planmode on", 11)
        await switch.arrived.wait()
        yield _tap(card, "a0")
        yield _tap(card, "a1", n=2)
        await _wait_for(lambda: transport.send_calls)  # the refusal
        yield _msg("/cancel", 12)
        await anyio.sleep(0.1)
        texts.extend(c["message"].text for c in transport.send_calls)
        go_on.set()
        switch.release.set()

    transport = FakeTransport()
    await codex.drive(script, transport=transport)
    assert texts[1:] == [_ALL_STOPPED]
    assert codex.runner.ran == []


async def test_1948_cancel_beside_a_tap_that_was_refused_at_once(
    codex: Any, scheduled: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    refusing, go_on = anyio.Event(), anyio.Event()

    async def answer(*_: Any, **__: Any) -> bool:
        refusing.set()
        await go_on.wait()
        return True

    monkeypatch.setattr(FakeBot, "answer_callback_query", answer)

    async def script() -> AsyncIterator[Any]:
        yield replace(_tap(_question(), "a0"), sender_id=99)
        await refusing.wait()
        yield _msg("/cancel", 12)
        await anyio.sleep(0.1)
        go_on.set()

    transport = await codex.drive(script, approver_user_ids=(CHAT,))
    assert [c["message"].text for c in transport.send_calls] == [_ALL_STOPPED]
    assert codex.runner.ran == []


async def test_1948_a_job_just_being_queued_is_still_found() -> None:
    """`/cancel` to a card whose message holds the lock, but isn't listed yet."""
    job = ThreadJob(
        chat_id=CHAT,
        user_msg_id=11,
        text="x",
        resume_token=ResumeToken("codex", CONV),
        progress_ref=MessageRef(CHAT, 5),
    )
    ran: list[Any] = []

    async def run_job(job: Any) -> None:
        ran.append(job)

    async with anyio.create_task_group() as tg:
        scheduler = ThreadScheduler(task_group=tg, run_job=run_job)
        tg.start_soon(scheduler.enqueue, job)
        while not scheduler._lock.locked():
            await anyio.lowlevel.checkpoint()
        assert scheduler.queued_for_chat(CHAT) == []
        assert await scheduler.cancel_queued(CHAT, 5) is job
    assert ran == []
