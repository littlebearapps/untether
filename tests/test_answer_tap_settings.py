"""#1922, #1924: a tapped answer that starts a new Codex run waits for the
settings commands on their way, as a typed one does, and says so if they take
too long."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from functools import partial
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

from tests import test_plan_auto_switch as _pas
from tests.telegram_fakes import FakeBot, FakeTransport
from tests.test_new_drops_queue import _msg, _wait_for
from tests.test_plan_auto_switch import _SlowSwitch
from tests.test_plan_card_order import CHAT, CONV, _tap
from tests.test_telegram_bridge import make_cfg
from untether.context import RunContext
from untether.telegram import settings_barrier
from untether.telegram.commands import dispatch
from untether.telegram.commands.dispatch import SETTINGS_FIRST_TOAST
from untether.utils import antigravity_plan as plan_mod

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
