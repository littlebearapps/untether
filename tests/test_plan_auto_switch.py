"""#1874: plan-auto approves a plan by itself only while the chat is still in
plan-auto (or looser) at that moment. #1881: /cancel before its run starts."""

from __future__ import annotations

import contextlib
import itertools
import threading
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

import untether.telegram.loop as telegram_loop
from tests.telegram_fakes import FakeBot
from tests.test_claude_control import _decode_event, _make_state_with_session
from tests.test_codex_app_server_runner import THREAD
from tests.test_new_drops_queue import (
    CardGatedTransport,
    _msg,
    _texts,
    _wait_for,
)
from tests.test_plan_card_order import CHAT, CONV, PROMPTS, _card, _drive, _tap
from untether import arrival_mode
from untether.events import EventFactory
from untether.model import CompletedEvent, ResumeToken, StartedEvent, UntetherEvent
from untether.runner import (
    REVIEW_CARD_KEY,
    JsonlSubprocessRunner,
    note_review_card_ref,
    prespawn_blocked_reason,
)
from untether.runner_bridge import _PLAIN_PRESPAWN_BLOCKS
from untether.runners import claude as claude_mod
from untether.runners import codex_app_server as gate
from untether.runners.antigravity import AntigravityRunner
from untether.runners.claude import ClaudeRunner, translate_claude_event
from untether.runners.mock import MockRunner
from untether.runners.run_options import (
    EngineRunOptions,
    apply_run_options,
    get_run_options,
    overrules_plan_auto,
)
from untether.settings import TelegramTopicsSettings
from untether.telegram import settings_barrier
from untether.telegram.chat_prefs import ChatPrefsStore, shared_prefs_store
from untether.telegram.commands.antigravity_plan import AntigravityPlanCommand
from untether.telegram.engine_overrides import EngineOverrides
from untether.telegram.topic_state import TopicStateStore, resolve_state_path
from untether.telegram.types import TelegramCallbackQuery
from untether.transport import MessageRef
from untether.utils import antigravity_plan as plan_mod
from untether.utils.paths import (
    reset_run_channel_id,
    reset_run_context,
    set_run_channel_id,
    set_run_context,
)

pytestmark = pytest.mark.anyio

APPROVE = PROMPTS["codex"]
LABELS = {"safe": "Safe", "ask-writes": "Ask before writes"}


@pytest.fixture(autouse=True)
def _fresh():
    plan_mod._reset_for_tests()
    yield
    plan_mod._reset_for_tests()


@pytest.mark.parametrize(
    ("engine", "now", "expected"),
    [
        ("codex", "plan-auto", None),
        ("codex", "plan", "plan"),
        ("codex", "ask-writes", "ask-writes"),
        ("codex", "safe", "safe"),
        ("codex", "ask", None),
        ("codex", None, None),  # /planmode off: Full auto
        ("codex", "review", None),
        ("claude", "plan-auto", None),
        ("claude", "plan", "plan"),
        ("claude", "manual", "default"),
        ("claude", "acceptEdits", "acceptEdits"),  # /planmode off
        ("claude", "bypassPermissions", None),
        ("claude", "auto", None),  # there no plan is put to anybody
        ("claude", None, None),
        ("claude", "something-new", "something-new"),
    ],
)
def test_which_modes_stop_it(engine: str, now: str | None, expected: str) -> None:
    runner = ClaudeRunner(claude_cmd="claude") if engine == "claude" else None
    assert overrules_plan_auto(engine, now, runner) == expected


def test_the_engines_own_config_counts() -> None:
    def claude(**config: Any) -> ClaudeRunner:
        return ClaudeRunner(claude_cmd="claude", **config)

    assert overrules_plan_auto("claude", None, claude(permission_mode="plan")) == "plan"
    own = claude(permission_mode="plan-auto")
    assert overrules_plan_auto("claude", None, own) is None
    # An allowlist of its own can't be compared, so the plan waits.
    listed = claude(allowed_tools=["Write"])
    assert overrules_plan_auto("claude", "dontAsk", listed) == "some tools"
    listed = claude(allowed_tools=["Bash", "Write"])
    assert overrules_plan_auto("claude", "dontAsk", listed) == "bash"
    unchecked = claude(dangerously_skip_permissions=True)
    assert overrules_plan_auto("claude", "plan", unchecked) is None


# --- Codex, through the poll loop ----------------------------------------------


class _Codex(MockRunner):
    """A plan turn that lasts until ``turn`` is set, with the real outcome."""

    transport = "app-server"  # else /planmode refuses

    def __init__(self) -> None:
        super().__init__(engine="codex")
        self.ran: list[tuple[str, str | None]] = []
        self.turn = anyio.Event()
        self.card: dict[str, Any] = {}

    async def run(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        text = prompt.rsplit("\n", 1)[-1]
        options = get_run_options()
        mode = options.permission_mode if options else None
        self.ran.append((text, mode))
        token = resume or ResumeToken("codex", CONV)
        if text == APPROVE:
            plan_mod.take_approved(token.value)
        plan_mod.turn_started(token.value)
        yield StartedEvent(engine="codex", resume=token, title="t")
        usage = None
        if text == "take your time":
            await anyio.sleep_forever()
        if text == "plan it":
            await self.turn.wait()
            state = gate.AppServerRunState(factory=EventFactory("codex"))
            state.plan, state.plan_auto = True, mode == "plan-auto"
            state.plan_text, state.thread_id = "# Kiwi\nMake kiwi.txt.", token.value
            answer, usage = gate.CodexAppServerRunner._plan_outcome(
                SimpleNamespace(),  # type: ignore[arg-type]
                state,
                "",
            )
            self.card = (usage or {})[REVIEW_CARD_KEY]
        yield CompletedEvent(
            engine="codex", resume=token, ok=True, answer="the plan", usage=usage
        )


@pytest.fixture
def codex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    runner = _Codex()
    monkeypatch.setattr(
        "tests.test_plan_card_order.PlanRunner", lambda *_a, **_k: runner
    )
    prefs = shared_prefs_store(tmp_path / "untether.toml")

    async def set_mode(mode: str | None) -> None:
        await prefs.set_engine_override(
            CHAT, "codex", EngineOverrides(permission_mode=mode) if mode else None
        )

    async def drive(script: Callable[[], AsyncIterator[Any]], **cfg: Any) -> Any:
        await set_mode("plan-auto")
        _, transport = await _drive(tmp_path, "codex", lambda *_: script(), **cfg)
        return transport

    return SimpleNamespace(runner=runner, set_mode=set_mode, drive=drive)


def _posted_after_finals(transport: Any) -> list[str]:
    return [
        part.text
        for call in transport.send_calls
        for part in call["message"].extra.get("followups", [])
    ]


def _labels(card: dict[str, Any]) -> list[str]:
    return [b["text"] for row in card["buttons"] for b in row]


@pytest.mark.parametrize(
    ("was", "mode"),
    [
        ("plan-auto", "plan"),
        ("plan-auto", "ask-writes"),
        ("plan-auto", "safe"),
        ("plan", "ask-writes"),  # #1962: a plan that waits for a tap, too
        ("plan", "safe"),
        ("plan", "something-new"),  # runs as Safe
    ],
)
async def test_a_stricter_mode_while_codex_plans(
    codex: Any, was: str, mode: str
) -> None:
    """The report: kiwi and lime were written after the switch."""

    async def script() -> AsyncIterator[Any]:
        await codex.set_mode(was)
        yield _msg("plan it", 11)
        await _wait_for(lambda: codex.runner.ran)
        await codex.set_mode(mode)
        codex.runner.turn.set()
        await _wait_for(lambda: codex.runner.card)

    transport = await codex.drive(script)
    assert codex.runner.ran == [("plan it", was)]  # nothing carried out
    card = codex.runner.card
    assert card["text"] in _posted_after_finals(transport)
    if mode != "plan":
        assert _labels(card) == []
        assert plan_mod.STRICTER_MODE.format(LABELS.get(mode, mode)) in card["text"]
        assert not plan_mod.approval_stands(card["id"])
    else:
        assert _labels(card) == ["✅ Approve Plan", "❌ Deny", "💬 Keep planning"]
        assert plan_mod.NOT_AUTO_ANY_MORE in card["text"]


async def test_the_card_then_works_like_any_other(codex: Any) -> None:
    async def script() -> AsyncIterator[Any]:
        yield _msg("plan it", 11)
        await _wait_for(lambda: codex.runner.ran)
        await codex.set_mode("plan")
        codex.runner.turn.set()
        await _wait_for(lambda: codex.runner.card)
        await anyio.sleep(0.05)
        yield _tap(plan_mod.peek(codex.runner.card["id"], CHAT))
        await _wait_for(lambda: len(codex.runner.ran) == 2)

    await codex.drive(script)
    # A person's tap in a Plan first chat isn't checked again.
    assert codex.runner.ran[1:] == [(APPROVE, "ask")]


@pytest.mark.parametrize("mode", ["plan-auto", "review", None])
async def test_otherwise_it_is_still_approved_by_itself(
    codex: Any, mode: str | None
) -> None:
    async def script() -> AsyncIterator[Any]:
        yield _msg("plan it", 11)
        await _wait_for(lambda: codex.runner.ran)
        await codex.set_mode(mode)
        codex.runner.turn.set()
        await _wait_for(lambda: len(codex.runner.ran) == 2)

    await codex.drive(script)
    assert codex.runner.card["auto_approve"] is True
    assert codex.runner.ran[1:] == [(APPROVE, "ask")]


@pytest.mark.parametrize("mode", ["plan", "safe"])
async def test_a_switch_before_the_queued_run_starts(
    codex: Any, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    enqueue = plan_mod.enqueue_approved

    async def switch_first(request_id: str, *, reply_to: int) -> bool:
        await codex.set_mode(mode)
        return await enqueue(request_id, reply_to=reply_to)

    monkeypatch.setattr(plan_mod, "enqueue_approved", switch_first)

    async def script() -> AsyncIterator[Any]:
        yield _msg("plan it", 11)
        codex.runner.turn.set()
        await _wait_for(lambda: codex.runner.card)

    transport = await codex.drive(script)
    assert codex.runner.card["auto_approve"] is True
    assert codex.runner.ran == [("plan it", "plan-auto")]
    (said,) = [t for t in _texts(transport) if "wasn't carried out" in t]
    assert "nothing was changed" in said and "Send a message to go on" in said
    # The plan stays in the chat; its card no longer claims to be carried out.
    assert not plan_mod.approval_stands(codex.runner.card["id"])


# --- a plan that a person approves (#1962) ----------------------------------------


@pytest.fixture
def bot(monkeypatch: pytest.MonkeyPatch) -> FakeBot:
    bot = FakeBot()
    monkeypatch.setattr("tests.test_plan_card_order.FakeBot", lambda: bot)
    return bot


async def _open_card(codex: Any) -> Any:
    """The card of a finished plan that waits for a tap."""
    await _wait_for(lambda: codex.runner.card)
    await anyio.sleep(0.05)
    plan = plan_mod.peek(codex.runner.card["id"], CHAT)
    assert plan is not None and plan.status == "pending"
    note_review_card_ref(plan.request_id, MessageRef(CHAT, 900))
    return plan


def _card_edits(transport: Any) -> list[tuple[str, Any]]:
    return [
        (call["message"].text, call["message"].extra.get("reply_markup"))
        for call in transport.edit_calls
        if call["ref"].message_id == 900
    ]


@pytest.mark.parametrize("mode", ["safe", "ask-writes", "something-new"])
@pytest.mark.parametrize("was", ["plan", "plan-auto"])
async def test_1962_approve_after_a_stricter_mode(
    codex: Any, bot: FakeBot, was: str, mode: str
) -> None:
    """The report: approved after the switch, and its file written, 7 of 7."""

    async def script() -> AsyncIterator[Any]:
        await codex.set_mode(was)
        yield _msg("plan it", 11)
        await _wait_for(lambda: codex.runner.ran)
        await codex.set_mode("plan")
        codex.runner.turn.set()
        plan = await _open_card(codex)
        await codex.set_mode(mode)
        yield _tap(plan)
        await _wait_for(lambda: bot.callback_calls)
        yield _tap(plan, n=2)

    transport = await codex.drive(script)
    assert codex.runner.ran == [("plan it", was)]
    label = LABELS.get(mode, mode)
    # Every edit of the card gives the reason, and none has a button.
    edits = _card_edits(transport)
    assert edits
    for text, markup in edits:
        assert text.endswith(plan_mod.STRICTER_MODE.format(label))
        assert markup == {"inline_keyboard": []}
    assert bot.callback_calls[0]["text"] == plan_mod.STRICTER_TOAST.format(label)
    assert plan_mod._APPROVED == {}


@pytest.mark.parametrize("mode", ["plan", "plan-auto", "ask", "review", "auto", None])
async def test_1962_approve_after_any_other_mode(
    codex: Any, bot: FakeBot, mode: str | None
) -> None:
    async def script() -> AsyncIterator[Any]:
        await codex.set_mode("plan")
        yield _msg("plan it", 11)
        codex.runner.turn.set()
        plan = await _open_card(codex)
        await codex.set_mode(mode)
        yield _tap(plan)
        yield _tap(plan, n=2)
        await _wait_for(lambda: len(codex.runner.ran) == 2)

    transport = await codex.drive(script)
    assert codex.runner.ran == [("plan it", "plan"), (APPROVE, "ask")]  # once
    assert "Codex is carrying it out (Ask me)" in _card_edits(transport)[0][0]
    assert bot.callback_calls[0]["text"] == "Approved"


@pytest.mark.parametrize("ends", ["saved", "refused", "stuck"])
@pytest.mark.parametrize("how", ["typed", "tapped"])
async def test_1962_approve_while_the_switch_is_being_saved(
    codex: Any, bot: FakeBot, monkeypatch: pytest.MonkeyPatch, how: str, ends: str
) -> None:
    """The tap waits for it. One that fails leaves the plan as it was; one that
    is stuck counts as stricter."""
    if ends == "stuck":
        monkeypatch.setattr(settings_barrier, "WAIT_S", 0.1)

    async def script() -> AsyncIterator[Any]:
        await codex.set_mode("plan")
        yield _msg("plan it", 11)
        codex.runner.turn.set()
        plan = await _open_card(codex)
        switch = _SlowSwitch(monkeypatch, fails=ends == "refused")
        yield (
            _config_tap("config:pm:safe")
            if how == "tapped"
            else _msg("/config pm:safe", 13)
        )
        await switch.arrived.wait()
        yield _tap(plan)
        await anyio.sleep(0.2)
        assert len(codex.runner.ran) == 1
        switch.release.set()
        await _wait_for(lambda: not settings_barrier.mode_changing(CHAT))

    transport = await codex.drive(script)
    assert codex.runner.ran[1:] == ([(APPROVE, "ask")] if ends == "refused" else [])
    said = {
        "saved": plan_mod.STRICTER_MODE.format("Safe"),
        "stuck": plan_mod.MODE_NOT_SETTLED,
        "refused": "Codex is carrying it out (Ask me).",
    }[ends]
    assert _card_edits(transport)[0][0].endswith(said)
    assert "Your settings change comes first…" in [
        call["text"] for call in bot.callback_calls
    ]


async def test_1962_a_switch_after_the_tap(
    codex: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nathan, 30 December: approved by hand and carried out without a further
    tap is unchanged, also when the chat is made stricter before the engine
    starts. Neither the check at the start (#1915) nor the approval's stops it."""
    checked: list[bool] = []
    real = _Codex.run

    async def run(self: Any, prompt: str, resume: Any) -> AsyncIterator[Any]:
        if prompt.endswith(APPROVE):
            await codex.set_mode("safe")
            await arrival_mode.check_start("codex")
            checked.append(plan_mod.carry_out(self.card["id"]))
        async for event in real(self, prompt, resume):
            yield event

    monkeypatch.setattr(_Codex, "run", run)

    async def script() -> AsyncIterator[Any]:
        await codex.set_mode("plan")
        yield _msg("plan it", 11)
        codex.runner.turn.set()
        yield _tap(await _open_card(codex))
        await _wait_for(lambda: len(codex.runner.ran) == 2)

    await codex.drive(script)
    assert checked == [True]
    assert codex.runner.ran[1:] == [(APPROVE, "ask")]


@pytest.mark.parametrize("then", ["ask", "fa"])
@pytest.mark.parametrize("safe", ["saved", "being saved"])
async def test_1962_a_looser_mode_right_after_the_tap(
    codex: Any, bot: FakeBot, monkeypatch: pytest.MonkeyPatch, safe: str, then: str
) -> None:
    """Updates count in the order they arrive, also from one poll."""

    async def script() -> AsyncIterator[Any]:
        await codex.set_mode("plan")
        yield _msg("plan it", 11)
        codex.runner.turn.set()
        plan = await _open_card(codex)
        if safe == "saved":
            await codex.set_mode("safe")
            switch = None
        else:
            switch = _SlowSwitch(monkeypatch)
            yield _config_tap("config:pm:safe")
            await switch.arrived.wait()
        yield _tap(plan)
        yield replace(_config_tap(f"config:pm:{then}"), callback_query_id="cq-2")
        if switch is not None:
            await anyio.sleep(0.05)
            switch.release.set()
        await _wait_for(lambda: not settings_barrier.mode_changing(CHAT))

    transport = await codex.drive(script)
    assert codex.runner.ran == [("plan it", "plan")]
    said = plan_mod.STRICTER_MODE.format("Safe")
    assert _card_edits(transport)[0][0].endswith(said)


async def test_1962_safe_right_after_the_tap(codex: Any, bot: FakeBot) -> None:
    """From the same poll: the tap came first, so the plan is carried out."""

    async def script() -> AsyncIterator[Any]:
        await codex.set_mode("plan")
        yield _msg("plan it", 11)
        codex.runner.turn.set()
        plan = await _open_card(codex)
        yield _tap(plan)
        yield _config_tap("config:pm:safe")
        await _wait_for(lambda: len(codex.runner.ran) == 2)

    await codex.drive(script)
    assert codex.runner.ran[1:] == [(APPROVE, "ask")]


async def test_1962_a_switch_that_hangs_after_the_tap(
    codex: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tap waits only for what was sent before it."""
    monkeypatch.setattr(settings_barrier, "WAIT_S", 0.1)

    async def script() -> AsyncIterator[Any]:
        await codex.set_mode("plan")
        yield _msg("plan it", 11)
        codex.runner.turn.set()
        plan = await _open_card(codex)
        switch = _SlowSwitch(monkeypatch)
        yield _tap(plan)
        yield _config_tap("config:pm:safe")
        await switch.arrived.wait()
        await _wait_for(lambda: len(codex.runner.ran) == 2)
        switch.release.set()

    await codex.drive(script)
    assert codex.runner.ran[1:] == [(APPROVE, "ask")]


@pytest.mark.parametrize("read", [True, False])
async def test_1962_plan_auto_with_settings_that_cannot_be_read(
    tmp_path: Path, codex: Any, read: bool
) -> None:
    """Approved by itself, then the file can't be read as its run starts."""
    checked: list[bool] = []

    async def script() -> AsyncIterator[Any]:
        yield _msg("plan it", 11)
        codex.runner.turn.set()
        await _wait_for(lambda: codex.runner.card)
        await _wait_for(lambda: len(codex.runner.ran) == 2)
        plan = _approved(auto=True)
        shared_prefs_store(tmp_path / "untether.toml")._loaded = read
        token = set_run_channel_id(CHAT)
        checked.append(plan_mod.carry_out(plan.request_id))
        reset_run_channel_id(token)

    await codex.drive(script)
    assert checked == [read]


@pytest.mark.parametrize(("before", "after"), [("safe", "ask"), ("ask", "safe")])
async def test_1962_a_switch_while_telegram_takes_the_toast(
    codex: Any, bot: FakeBot, before: str, after: str
) -> None:
    """The mode at the tap counts, as the toast says it."""
    answer = bot.answer_callback_query

    async def slow(*args: Any, **kwargs: Any) -> Any:
        await codex.set_mode(after)
        return await answer(*args, **kwargs)

    bot.answer_callback_query = slow  # type: ignore[method-assign]

    async def script() -> AsyncIterator[Any]:
        await codex.set_mode("plan")
        yield _msg("plan it", 11)
        codex.runner.turn.set()
        plan = await _open_card(codex)
        await codex.set_mode(before)
        yield _tap(plan)
        await _wait_for(lambda: bot.callback_calls)

    transport = await codex.drive(script)
    approved = before == "ask"
    assert codex.runner.ran[1:] == ([(APPROVE, "ask")] if approved else [])
    said = bot.callback_calls[0]["text"]
    assert said == ("Approved" if approved else plan_mod.STRICTER_TOAST.format("Safe"))
    assert ("Not carried out" in _card_edits(transport)[0][0]) is not approved


@pytest.mark.parametrize("mode", ["plan", "workspace", "ask", "full", None])
async def test_1962_antigravitys_plans_keep_what_their_card_promises(
    tmp_path: Path, mode: str | None
) -> None:
    plan = _card("antigravity")

    async def script(runner: Any, _transport: Any) -> AsyncIterator[Any]:
        await shared_prefs_store(tmp_path / "untether.toml").set_engine_override(
            CHAT, "antigravity", EngineOverrides(permission_mode=mode), sets_mode=True
        )
        yield _tap(plan)
        await _wait_for(lambda: runner.ran)

    runner, transport = await _drive(tmp_path, "antigravity", script)
    assert (runner.ran, runner.modes) == ([PROMPTS["antigravity"]], ["workspace"])
    assert "carrying it out (Workspace)" in _card_edits(transport)[0][0]


async def test_1962_a_card_that_arrives_after_the_switch() -> None:
    """It waits behind the plan's own messages, then for Telegram."""
    from untether.runner_bridge import _append_review_card
    from untether.telegram.bridge import TelegramTransport
    from untether.transport import RenderedMessage

    now: list[str | None] = [None]
    arrival_mode.install_plan_auto_check(None, than_plan=lambda *_: now[0])
    for switch in ("behind the plan", "on its way", "never"):
        now[0] = None
        plan = _card("codex")
        card = {
            "id": plan.request_id,
            "text": plan_mod.plan_card_text(plan),
            "buttons": plan_mod.keyboard(plan.request_id, engine="codex"),
        }
        bot = FakeBot()
        send = bot.send_message

        async def send_message(*args: Any, _switch: str = switch, **kw: Any) -> Any:
            last = kw["text"] == "the plan" if "behind" in _switch else True
            if last and _switch != "never":
                now[0] = "Safe"
            return await send(*args, **kw)  # noqa: B023

        bot.send_message = send_message  # type: ignore[method-assign]
        transport = TelegramTransport(bot)
        final = _append_review_card(
            RenderedMessage(text="the plan"), {REVIEW_CARD_KEY: card}, transport
        )
        if switch == "on its way":  # only once the card itself is being sent
            (card_part,) = final.extra["followups"]
            await transport._send_followups(
                chat_id=CHAT,
                followups=[card_part],
                reply_to_message_id=None,
                message_thread_id=None,
                notify=True,
            )
        else:
            await transport.send(channel_id=CHAT, message=final)
        shown = [*bot.send_calls, *bot.edit_calls][-1]
        buttons = str(shown["reply_markup"])
        assert ("agy_plan:approve" in buttons) is (switch == "never"), switch
        assert ("Not carried out" in shown["text"]) is (switch != "never"), switch
        assert (plan.status == "pending") is (switch == "never")


async def test_1962_an_approval_taken_back_in_a_stricter_mode() -> None:
    """A plan that approved itself, then a newer message (#1925): its card gets
    its buttons back, but not in a chat that is stricter by now."""
    from tests.telegram_fakes import FakeTransport
    from untether.telegram.commands.antigravity_plan import hold_for_message

    for mode in (None, "Safe"):
        plan = _approved(auto=True)
        note_review_card_ref(plan.request_id, MessageRef(CHAT, 900))
        arrival_mode.install_plan_auto_check(None, than_plan=lambda *_, m=mode: m)
        transport = FakeTransport()
        await hold_for_message(transport, plan.request_id)
        ((text, markup),) = _card_edits(transport)
        assert ("agy_plan:approve" in str(markup)) is (mode is None)
        assert (plan_mod.NEWER_MESSAGE_FIRST in text) is (mode is None)
        assert ("Not carried out" in text) is (mode is not None)


@pytest.mark.parametrize("mode", ["safe", None])
async def test_1962_a_card_in_a_topic(
    tmp_path: Path, codex: Any, monkeypatch: pytest.MonkeyPatch, mode: str | None
) -> None:
    """The card's own topic counts, also for a tap that doesn't name it."""
    topics = TopicStateStore(resolve_state_path(tmp_path / "untether.toml"))
    monkeypatch.setattr(telegram_loop, "TopicStateStore", lambda _path: topics)
    plan = _card("codex")
    plan.thread_id = 7

    async def script() -> AsyncIterator[Any]:
        await codex.set_mode("plan")
        await topics.set_engine_override(
            CHAT, 7, "codex", EngineOverrides(permission_mode=mode) if mode else None
        )
        yield _tap(plan)
        await _wait_for(lambda: codex.runner.ran or plan.status == "outdated")

    await codex.drive(script, topics=TelegramTopicsSettings(enabled=True, scope="main"))
    assert codex.runner.ran == ([] if mode else [(APPROVE, "ask")])


async def test_1962_the_topics_mode_and_unread_settings(
    tmp_path: Path, codex: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    topics = TopicStateStore(resolve_state_path(tmp_path / "untether.toml"))
    await topics.set_engine_override(
        CHAT, 7, "codex", EngineOverrides(permission_mode="safe")
    )
    monkeypatch.setattr(telegram_loop, "TopicStateStore", lambda _path: topics)
    seen: list[str | None] = []

    async def script() -> AsyncIterator[Any]:
        def check(thread_id: int | None) -> str | None:
            return arrival_mode.stricter_than_plan(CHAT, thread_id, "codex", "ask")

        await codex.set_mode("plan")
        seen.extend([check(7), check(8), check(None)])
        topics._loaded = False  # its file couldn't be read
        seen.extend([check(8), check(None)])
        shared_prefs_store(tmp_path / "untether.toml")._loaded = False
        seen.append(check(None))
        return
        yield

    await codex.drive(script, topics=TelegramTopicsSettings(enabled=True, scope="main"))
    unread = "a mode Untether can't read right now"
    assert seen == ["Safe", None, None, unread, None, unread]


class _SlowSwitch:
    """A change of mode that has reached the bot: saved only once ``release`` is
    set, or not at all (``fails``)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, fails: bool = False):
        self.arrived, self.release = anyio.Event(), anyio.Event()
        original = ChatPrefsStore.get_engine_override

        async def slow(store: Any, *args: Any) -> Any:
            if isinstance(arrival_mode.SOURCE.get(), anyio.Event):
                self.arrived.set()
                await self.release.wait()
                if fails:
                    raise OSError("disk full")
            return await original(store, *args)

        monkeypatch.setattr(ChatPrefsStore, "get_engine_override", slow)


def _config_tap(data: str) -> TelegramCallbackQuery:
    return TelegramCallbackQuery(
        transport="telegram",
        chat_id=CHAT,
        message_id=700,
        callback_query_id="cq-config",
        data=data,
        sender_id=CHAT,
        raw={"message": {"chat": {"id": CHAT, "type": "private"}}},
    )


@pytest.mark.parametrize("how", ["typed", "behind another", "tapped"])
async def test_1916_a_switch_that_is_not_saved_yet(
    codex: Any, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The report: approved, and its file written, 0.03 s before the save."""

    async def script() -> AsyncIterator[Any]:
        yield _msg("plan it", 11)
        await _wait_for(lambda: codex.runner.ran)
        switch = _SlowSwitch(monkeypatch)
        if how == "behind another":
            yield _msg("/reasoning set high", 12)
        yield (
            _config_tap("config:pm:plan")
            if how == "tapped"
            else _msg("/planmode on", 13)
        )
        await switch.arrived.wait()
        codex.runner.turn.set()
        with anyio.fail_after(3):  # the turn doesn't wait for the command
            await _wait_for(lambda: codex.runner.card)
        switch.release.set()
        await _wait_for(lambda: not settings_barrier.mode_changing(CHAT))
        await anyio.sleep(0.05)

    transport = await codex.drive(script)
    assert codex.runner.ran == [("plan it", "plan-auto")]
    card = codex.runner.card
    assert plan_mod.MODE_BEING_CHANGED in card["text"]
    assert card["text"] in _posted_after_finals(transport)
    assert "Approve" in _labels(card)[0]


@pytest.mark.parametrize("fails", [True, False])
async def test_1916_a_switch_between_the_approval_and_its_run(
    codex: Any, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """The run waits for it; one that fails leaves everything as it was."""
    enqueue = plan_mod.enqueue_approved
    at_the_queue, go_on = anyio.Event(), anyio.Event()

    async def later(request_id: str, *, reply_to: int) -> bool:
        at_the_queue.set()
        await go_on.wait()
        return await enqueue(request_id, reply_to=reply_to)

    monkeypatch.setattr(plan_mod, "enqueue_approved", later)

    async def script() -> AsyncIterator[Any]:
        yield _msg("plan it", 11)
        codex.runner.turn.set()
        await at_the_queue.wait()
        switch = _SlowSwitch(monkeypatch, fails=fails)
        yield _msg("/planmode on", 12)
        await switch.arrived.wait()
        go_on.set()
        await anyio.sleep(0.1)
        assert len(codex.runner.ran) == 1
        switch.release.set()
        await _wait_for(lambda: not settings_barrier.mode_changing(CHAT))
        await anyio.sleep(0.2)

    transport = await codex.drive(script)
    assert codex.runner.ran[1:] == ([(APPROVE, "ask")] if fails else [])
    said = [t for t in _texts(transport) if "wasn't carried out" in t]
    assert len(said) == (0 if fails else 1)


async def test_1916_after_a_failed_switch_plans_approve_themselves_again(
    codex: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def script() -> AsyncIterator[Any]:
        switch = _SlowSwitch(monkeypatch, fails=True)
        yield _msg("/planmode on", 11)
        await switch.arrived.wait()
        switch.release.set()
        yield _msg("plan it", 12)
        codex.runner.turn.set()
        await _wait_for(lambda: len(codex.runner.ran) == 2)

    await codex.drive(script)
    assert codex.runner.card["auto_approve"] is True


async def test_a_newer_message_comes_first(codex: Any) -> None:
    """As for a tap (#1822)."""

    async def script() -> AsyncIterator[Any]:
        yield _msg("plan it", 11)
        await _wait_for(lambda: codex.runner.ran)
        yield _msg("/queue make it lime", 12)
        await anyio.sleep(0.1)
        codex.runner.turn.set()
        await _wait_for(lambda: len(codex.runner.ran) == 2)

    transport = await codex.drive(script)
    assert [text for text, _ in codex.runner.ran] == ["plan it", "make it lime"]
    assert plan_mod.NEWER_MESSAGE_FIRST in codex.runner.card["text"]
    assert "Approve" in _labels(codex.runner.card)[0]
    assert not any("wasn't carried out" in text for text in _texts(transport))


@pytest.mark.parametrize("then", ["it runs", "it is dropped"])
@pytest.mark.parametrize("window", ["card being sent", "queued", "looking up"])
async def test_1925_a_message_between_the_approval_and_its_run(
    codex: Any, monkeypatch: pytest.MonkeyPatch, window: str, then: str
) -> None:
    """The report: "Stop, don't create that file" reached the bot 5 to 12 s
    before the run that created it."""
    at_the_gate, go_on = anyio.Event(), anyio.Event()

    def gated(original: Any, only: Callable[..., bool]) -> Any:
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            if only(kwargs):
                at_the_gate.set()
                await go_on.wait()
            return await original(*args, **kwargs)

        return wrapper

    if window == "card being sent":
        enqueue = plan_mod.enqueue_approved
        monkeypatch.setattr(
            plan_mod, "enqueue_approved", gated(enqueue, lambda _: True)
        )
    elif window == "queued":
        run_engine = telegram_loop.run_engine
        monkeypatch.setattr(
            telegram_loop,
            "run_engine",
            gated(run_engine, lambda k: k["text"] == APPROVE),
        )

    async def script() -> AsyncIterator[Any]:
        if window == "looking up":
            loop_free = threading.Event()

            def slow(context: Any) -> Any:
                anyio.from_thread.run_sync(at_the_gate.set)
                loop_free.wait(5)
                return Path("/proj")

            monkeypatch.setattr(plan_mod, "_RESOLVE_CWD", slow)
            monkeypatch.setattr(gate, "get_run_base_dir", lambda: Path("/proj"))
        yield _msg("plan it", 10)
        codex.runner.turn.set()
        await at_the_gate.wait()
        rid = codex.runner.card["id"]
        assert codex.runner.card["auto_approve"] is True
        note_review_card_ref(rid, MessageRef(channel_id=CHAT, message_id=900))
        yield _msg("stop, don't", 11)
        await transport.card_in_flight.wait()  # its own card takes seconds
        go_on.set()
        if window == "looking up":
            loop_free.set()
        await _wait_for(lambda: not plan_mod.approval_stands(rid))
        await anyio.sleep(0.05)
        assert plan_mod.peek(rid, CHAT).status == "pending"
        if then == "it is dropped":
            yield _msg("/cancel", 12)
            await anyio.sleep(0.05)
            transport.release.set()
            await anyio.sleep(0.1)
            plan_mod.peek(rid, CHAT).cwd = None  # "/proj" exists only above
            yield _tap(plan_mod.peek(rid, CHAT))
        transport.release.set()
        await _wait_for(lambda: len(codex.runner.ran) == 2)

    transport = CardGatedTransport()
    await codex.drive(script, transport=transport)
    ran = [text for text, _ in codex.runner.ran]
    second = "stop, don't" if then == "it runs" else APPROVE
    assert ran == ["plan it", second]
    edits = [c for c in transport.edit_calls if c["ref"].message_id == 900]
    assert plan_mod.NEWER_MESSAGE_FIRST in edits[0]["message"].text
    buttons = edits[0]["message"].extra["reply_markup"]["inline_keyboard"]
    assert "Approve" in buttons[0][0]["text"]
    assert not any("wasn't carried out" in text for text in _texts(transport))


@pytest.mark.parametrize("what", ["/continue stop", "refused by the settings"])
async def test_1925_a_message_that_was_refused_still_counts(
    codex: Any, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """`/continue stop, don't` was refused as busy (#1931), and with it gone from
    the queue the plan went ahead."""
    at_the_gate, go_on = anyio.Event(), anyio.Event()
    run_engine = telegram_loop.run_engine

    async def gated(*args: Any, **kwargs: Any) -> Any:
        if kwargs["text"] == APPROVE:
            at_the_gate.set()
            await go_on.wait()
        elif kwargs["text"] == "stop":
            return None  # refused before the engine
        return await run_engine(*args, **kwargs)

    monkeypatch.setattr(telegram_loop, "run_engine", gated)

    async def script() -> AsyncIterator[Any]:
        yield _msg("plan it", 10)
        codex.runner.turn.set()
        await at_the_gate.wait()
        rid = codex.runner.card["id"]
        if what == "/continue stop":
            yield _msg(what, 11)
        else:
            monkeypatch.setattr(settings_barrier, "WAIT_S", 0.05)
            switch = _SlowSwitch(monkeypatch)
            yield _msg("/model set gpt-x", 11)
            await switch.arrived.wait()
            yield _msg("stop, don't", 12)
        await anyio.sleep(0.2)
        assert not plan_mod._MESSAGE_WAITING(plan_mod.peek(rid, CHAT))  # it's gone
        go_on.set()
        await _wait_for(lambda: not plan_mod.approval_stands(rid))
        await anyio.sleep(0.05)
        assert plan_mod.peek(rid, CHAT).status == "pending"
        yield _tap(plan_mod.peek(rid, CHAT))  # a person's Approve stands
        await _wait_for(lambda: len(codex.runner.ran) == 2)

    await codex.drive(script)
    assert [text for text, _ in codex.runner.ran] == ["plan it", APPROVE]


@pytest.mark.parametrize("mode", ["plan-auto", "plan"])
async def test_1925_cancelling_the_newer_message_closes_the_card(
    codex: Any, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Its run had begun, so the plan was over, but the card kept its buttons
    and "this plan waits for you": only a finished run took them off."""
    at_the_gate, go_on = anyio.Event(), anyio.Event()
    enqueue = plan_mod.enqueue_approved

    async def gated(*args: Any, **kwargs: Any) -> Any:
        at_the_gate.set()
        await go_on.wait()
        return await enqueue(*args, **kwargs)

    monkeypatch.setattr(plan_mod, "enqueue_approved", gated)
    cards: list[str] = []

    async def script() -> AsyncIterator[Any]:
        await codex.set_mode(mode)
        yield _msg("plan it", 10)
        codex.runner.turn.set()
        await _wait_for(lambda: codex.runner.card)
        rid = codex.runner.card["id"]
        cards.append(rid)
        note_review_card_ref(rid, MessageRef(channel_id=CHAT, message_id=900))
        if mode == "plan-auto":
            await at_the_gate.wait()
        yield _msg("take your time", 11)
        await transport.card_in_flight.wait()
        go_on.set()
        await anyio.sleep(0.05)
        transport.release.set()
        await _wait_for(lambda: len(codex.runner.ran) == 2)
        yield _msg("/cancel", 12)
        await anyio.sleep(0.2)

    transport = CardGatedTransport()
    await codex.drive(script, transport=transport)
    edits = [c["message"] for c in transport.edit_calls if c["ref"].message_id == 900]
    assert "No longer current" in edits[-1].text
    assert edits[-1].extra["reply_markup"] == {"inline_keyboard": []}
    assert plan_mod.claim(cards[0], CHAT, "later")[0] == "closed"
    assert APPROVE not in [text for text, _ in codex.runner.ran]


def test_1925_a_cancelled_plan_turn_leaves_its_old_card_to_be_closed() -> None:
    """Antigravity: the turn had begun to rewrite the plan."""
    plan = _card("antigravity")
    plan_mod.turn_started(CONV, hold=True)
    assert plan_mod.dead_cards([CONV]) == []  # it may still be approved after
    plan_mod.supersede(CONV)
    plan_mod.plan_turn_ended(CONV)
    assert plan_mod.dead_cards([None, CONV, "other"]) == [plan.request_id]
    (closed,) = plan_mod.retire([plan.request_id], "closed")
    assert "No longer current" in closed["text"]
    assert plan_mod.dead_cards([CONV]) == []


async def test_1925_a_message_counts_from_its_arrival(
    codex: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its routing reads the chat's settings before it is in any line."""
    plan = _card("codex")
    seen: list[bool] = []
    reply_is_from_self = telegram_loop.reply_is_from_self

    def routing(*args: Any) -> bool:
        seen.append(plan_mod.on_hold(plan))
        return reply_is_from_self(*args)

    monkeypatch.setattr(telegram_loop, "reply_is_from_self", routing)

    async def script() -> AsyncIterator[Any]:
        codex.runner.turn.set()
        yield replace(_msg("/verbose on", 9), reply_to_text="done")
        yield replace(_msg("hello", 10), reply_to_text="done")
        await _wait_for(lambda: codex.runner.ran)
        await anyio.sleep(0.05)
        seen.append(plan_mod.on_hold(plan))

    await codex.drive(script)
    assert seen == [False, True, False]


# --- /cancel before the approved run starts (#1881) ------------------------------


@pytest.mark.parametrize("how", ["plain", "reply to the card"])
@pytest.mark.parametrize("window", ["answer being sent", "queued", "after a tap"])
async def test_cancel_withdraws_the_approved_plan(
    codex: Any, monkeypatch: pytest.MonkeyPatch, window: str, how: str
) -> None:
    """The report: "nothing running in this chat", then the files were written."""
    waiting, release = anyio.Event(), anyio.Event()

    def held(original: Any, only: Callable[..., bool]) -> Any:
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            if only(kwargs):
                waiting.set()
                await release.wait()
            return await original(*args, **kwargs)

        return wrapper

    if window == "answer being sent":
        enqueue = plan_mod.enqueue_approved
        monkeypatch.setattr(
            plan_mod, "enqueue_approved", held(enqueue, lambda _k: True)
        )
    else:
        run_engine = telegram_loop.run_engine
        monkeypatch.setattr(
            telegram_loop,
            "run_engine",
            held(run_engine, lambda k: k["text"] == APPROVE),
        )

    async def script() -> AsyncIterator[Any]:
        yield _msg("plan it", 11)
        await _wait_for(lambda: codex.runner.ran)
        if window == "after a tap":
            await codex.set_mode("plan")
        codex.runner.turn.set()
        await _wait_for(lambda: codex.runner.card)
        rid = codex.runner.card["id"]
        note_review_card_ref(rid, MessageRef(channel_id=CHAT, message_id=900))
        plan_mod.note_card_message(rid, 900)
        if window == "after a tap":
            await anyio.sleep(0.05)
            yield _tap(plan_mod.peek(rid, CHAT))
        await waiting.wait()
        reply_to = 900 if how == "reply to the card" else None
        yield replace(_msg("/cancel", 12), reply_to_message_id=reply_to)
        await anyio.sleep(0.2)
        release.set()

    transport = await codex.drive(script)
    assert [text for text, _ in codex.runner.ran] == ["plan it"]
    said = _texts(transport)
    assert "❌ cancelled the approved plan before it started." in said
    assert not any("nothing" in t and "running" in t for t in said)
    assert not any("wasn't carried out" in t for t in said)  # told once
    (*_, card) = [
        call["message"].text
        for call in transport.edit_calls
        if call["ref"].message_id == 900
    ]
    assert "Approved, but not carried out — nothing was changed." in card


@pytest.mark.parametrize("engine", ["codex", "antigravity"])
@pytest.mark.parametrize("window", ["tap being handled", "queued"])
@pytest.mark.parametrize(
    ("cancel", "withdrawn"),
    [
        ({}, True),
        ({"reply_to_message_id": 900}, True),
        # Meant for another message, chat or topic: the plan stands.
        ({"reply_to_message_id": 77}, False),
        ({"chat_id": CHAT + 1}, False),
        ({"thread_id": 5, "is_topic_message": True, "is_forum": True}, False),
    ],
)
async def test_cancel_after_a_tap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    engine: str,
    window: str,
    cancel: dict[str, Any],
    withdrawn: bool,
) -> None:
    waiting, release = anyio.Event(), anyio.Event()
    if window == "queued":
        run_engine = telegram_loop.run_engine

        async def held(*args: Any, **kwargs: Any) -> Any:
            waiting.set()
            await release.wait()
            return await run_engine(*args, **kwargs)

        monkeypatch.setattr(telegram_loop, "run_engine", held)
    else:
        handle = AntigravityPlanCommand.handle

        async def slow(self: Any, ctx: Any) -> Any:
            waiting.set()
            await release.wait()
            return await handle(self, ctx)

        monkeypatch.setattr(AntigravityPlanCommand, "handle", slow)
    plan = _card(engine)
    plan_mod.note_card_message(plan.request_id, 900)
    note_review_card_ref(plan.request_id, MessageRef(CHAT, 900))

    async def script(runner: Any, _t: Any) -> AsyncIterator[Any]:
        yield _tap(plan)
        await waiting.wait()
        yield replace(_msg("/cancel", 12), **cancel)
        await anyio.sleep(0.1)
        release.set()
        if not withdrawn:
            await _wait_for(lambda: runner.ran)

    runner, transport = await _drive(tmp_path, engine, script)
    assert runner.ran == ([] if withdrawn else [PROMPTS[engine]])
    said = "❌ cancelled the approved plan before it started."
    assert (said in _texts(transport)) is withdrawn
    if withdrawn:
        assert not any("wasn't carried out" in t for t in _texts(transport))
        texts = [c["message"].text for c in transport.edit_calls]
        assert "Approved, but not carried out" in texts[-1]


@pytest.mark.parametrize("engine", ["codex", "antigravity"])
@pytest.mark.parametrize("how", ["plain", "reply to its card"])
@pytest.mark.parametrize("window", ["before the spawn", "just spawned"])
async def test_1889_cancel_while_the_approved_run_starts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    engine: str,
    how: str,
    window: str,
) -> None:
    """The run is there but has no session yet, so nothing linked it to the
    plan: its card went on saying that the plan is being carried out."""
    waiting = anyio.Event()

    async def held(*_: Any, **__: Any) -> None:
        waiting.set()
        await anyio.sleep(0.2)

    if window == "before the spawn":
        monkeypatch.setattr("untether.runner_bridge._hold_for_ram", held)
    else:

        async def run(self: Any, prompt: str, resume: Any) -> AsyncIterator[Any]:
            assert plan_mod.take_approved(CONV) is not None
            waiting.set()
            await anyio.sleep_forever()
            yield

        monkeypatch.setattr("tests.test_plan_card_order.PlanRunner.run", run)
    plan = _card(engine)
    plan_mod.note_card_message(plan.request_id, 900)
    note_review_card_ref(plan.request_id, MessageRef(CHAT, 900))

    async def script(_runner: Any, transport: Any) -> AsyncIterator[Any]:
        yield _tap(plan)
        await waiting.wait()
        started = [
            call["ref"].message_id
            for call in transport.send_calls
            if "starting" in call["message"].text
        ]
        reply_to = started[-1] if how != "plain" else None
        yield replace(_msg("/cancel", 12), reply_to_message_id=reply_to)

    runner, transport = await _drive(tmp_path, engine, script)
    assert runner.ran == []
    (*_, card) = [
        call["message"].text
        for call in transport.edit_calls
        if call["ref"].message_id == 900
    ]
    assert "Approved, but not carried out — nothing was changed." in card


@pytest.mark.parametrize("engine", ["codex", "antigravity"])
@pytest.mark.parametrize(
    "end", ["cancelled while starting", "refused before the spawn"]
)
async def test_1889_no_approval_outlives_its_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str, end: str
) -> None:
    """Minutes later /cancel, meant for a prompt, found the old approval: it
    said the plan was cancelled, and the prompt ran."""
    waiting = anyio.Event()
    if end == "cancelled while starting":

        async def held(*_: Any, **__: Any) -> None:
            waiting.set()
            await anyio.sleep(0.2)

        monkeypatch.setattr("untether.runner_bridge._hold_for_ram", held)
    elif end == "refused before the spawn":

        async def refuse(self: Any, prompt: str, resume: Any) -> AsyncIterator[Any]:
            waiting.set()
            yield CompletedEvent(engine=engine, ok=False, answer="", error="no")

        monkeypatch.setattr("tests.test_plan_card_order.PlanRunner.run", refuse)
    plan = _card(engine)
    plan_mod.note_card_message(plan.request_id, 900)
    note_review_card_ref(plan.request_id, MessageRef(CHAT, 900))

    async def script(_runner: Any, transport: Any) -> AsyncIterator[Any]:
        yield _tap(plan)
        await waiting.wait()
        if end == "cancelled while starting":
            yield _msg("/cancel", 12)
        await anyio.sleep(0.4)

    runner, transport = await _drive(tmp_path, engine, script, plan_mode=False)
    assert PROMPTS[engine] not in runner.ran
    assert plan_mod._APPROVED == {}
    assert plan_mod.cancel_approved(lambda _: True) == []
    (*_, card) = [
        call["message"].text
        for call in transport.edit_calls
        if call["ref"].message_id == 900
    ]
    assert "Approved, but not carried out — nothing was changed." in card


@pytest.mark.parametrize(
    ("engine", "then"),
    [
        *itertools.product(
            ["codex", "antigravity"], ["run anyway", "cancel", "expires"]
        ),
        # A further tap: the chat's mode counts again, also for a plan that a
        # person approved. Plan mode is where such a chat normally is.
        ("codex", "safe"),
        ("codex", "ask-writes"),
        ("codex", "plan"),
        ("antigravity", "plan"),
        ("antigravity", "plan by config"),
    ],
)
async def test_1889_an_approved_plan_past_the_daily_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str, then: str
) -> None:
    """The refused run can still come: its approval waits for **Run anyway**."""
    monkeypatch.setattr("untether.budget_gate.daily_gate", lambda _options: (2.0, 1.0))
    plan = _card(engine)
    plan_mod.note_card_message(plan.request_id, 900)
    note_review_card_ref(plan.request_id, MessageRef(CHAT, 900))
    stood: list[bool] = []
    if then == "plan by config":
        monkeypatch.setattr(
            MockRunner, "default_permission_mode", "plan", raising=False
        )

    async def script(runner: Any, transport: Any) -> AsyncIterator[Any]:
        def notice() -> Any:
            return next(
                (c for c in transport.send_calls if "budget:run" in str(c)), None
            )

        yield _tap(plan)
        await _wait_for(notice)
        await anyio.sleep(0.1)  # the refused job is over
        stood.append(plan_mod.approval_stands(plan.request_id))
        if then == "expires":
            plan.created_at -= plan_mod.PENDING_TTL_S + 1
            return
        if then == "cancel":
            yield _msg("/cancel", 12)
            await anyio.sleep(0.1)
            return
        if then in ("safe", "ask-writes", "plan"):
            await shared_prefs_store(tmp_path / "untether.toml").set_engine_override(
                CHAT, engine, EngineOverrides(permission_mode=then), sets_mode=True
            )
        call = notice()
        ((button,),) = call["message"].extra["reply_markup"]["inline_keyboard"]
        yield replace(
            _tap(plan), message_id=call["ref"].message_id, data=button["callback_data"]
        )
        refused = "this chat is in a stricter mode now"
        await _wait_for(lambda: runner.ran or refused in str(_texts(transport)))

    runner, transport = await _drive(tmp_path, engine, script)
    assert stood == [True]
    assert runner.ran == ([PROMPTS[engine]] if "plan" in then or "run" in then else [])
    if then in ("safe", "ask-writes"):
        assert "this chat is in a stricter mode now" in str(_texts(transport))
    assert plan_mod.cancel_approved(lambda _: True) == []  # nothing is left
    assert plan_mod._APPROVED == {}
    if then == "cancel":
        assert "❌ cancelled the approved plan before it started." in _texts(transport)
        assert not plan_mod.carry_out(plan.request_id)  # a late tap runs nothing


@pytest.mark.parametrize("engine", ["codex", "antigravity"])
@pytest.mark.parametrize("reply", [True, False])
async def test_1889_cancelling_the_queued_card_withdraws_the_plan(
    engine: str, reply: bool
) -> None:
    from tests.telegram_fakes import FakeTransport
    from tests.test_telegram_bridge import make_cfg
    from untether.scheduler import ThreadJob
    from untether.telegram.commands.cancel import handle_cancel

    plan = _approved(engine)
    job = ThreadJob(
        chat_id=CHAT,
        user_msg_id=900,
        text=PROMPTS[engine],
        resume_token=ResumeToken(engine, CONV),
        context=plan_mod.approve_context(plan),
        progress_ref=MessageRef(CHAT, 5),
    )

    async def cancel_queued(*_: Any) -> ThreadJob:
        return job

    scheduler: Any = SimpleNamespace(
        cancel_queued=cancel_queued,
        queued_for_chat=lambda *_a, **_k: [job],
        drop_unwritten_answers=lambda *_a, **_k: None,
    )
    transport = FakeTransport()
    msg = replace(_msg("/cancel", 12), reply_to_message_id=5 if reply else None)
    await handle_cancel(make_cfg(transport), msg, {}, scheduler)
    assert plan_mod._APPROVED == {}
    assert "cancelled" in transport.edit_calls[-1]["message"].text
    assert transport.send_calls == []  # the card says it


@pytest.mark.parametrize("engine", ["codex", "antigravity"])
@pytest.mark.parametrize("beside", ["nothing", "a stopping run"])
async def test_1889_cancel_takes_the_plan_and_the_message(
    tmp_path: Path, engine: str, beside: str
) -> None:
    """A plan that is about to run never hides a message that waits in line."""
    from tests.telegram_fakes import FakeTransport
    from tests.test_live_session_control import _task
    from tests.test_telegram_bridge import make_cfg
    from untether.telegram import arrival_order
    from untether.telegram.commands.cancel import handle_cancel

    plan = _approved(engine)
    transport = FakeTransport()
    running = {}
    if beside != "nothing":
        stopping = _task(live=True, idle=False)
        stopping.cancel_requested.set()
        running[MessageRef(CHAT, 1)] = stopping
    ticket = arrival_order.take((CHAT, None, None))
    try:
        await handle_cancel(make_cfg(transport), _msg("/cancel", 12), running)
    finally:
        arrival_order.done(ticket)
    assert ticket.dropped_by == "cancel"
    assert not plan_mod.approval_stands(plan.request_id)
    assert (
        "❌ cancelled the approved plan before it started and the message you just"
        " sent."
    ) in _texts(transport)
    assert "already stopping it." not in _texts(transport)


def test_cancel_leaves_other_topics_and_chats_alone() -> None:
    plans = []
    for n, (chat, thread) in enumerate([(CHAT, 7), (CHAT, 8), (CHAT + 1, 7)]):
        plans.append(
            plan_mod.register(
                engine="codex",
                conversation_id=f"c{n}",
                name="p",
                channel_id=chat,
                thread_id=thread,
                context=None,
                cwd=None,
                originator=None,
            )
        )
        plan_mod.resolve(plans[n].request_id, "approve")
    gone = plan_mod.cancel_approved(lambda p: p.channel_id == CHAT and p.thread_id == 7)
    assert gone == [plans[0].request_id]
    assert [plan_mod.approval_stands(p.request_id) for p in plans] == [
        False,
        True,
        True,
    ]


# --- the approval is taken right before the engine starts (#1881) ----------------


def _approved(engine: str = "codex", auto: bool = False, session: str = CONV) -> Any:
    plan = _card(engine)
    plan.conversation_id = session
    plan_mod.resolve(plan.request_id, "approve")
    if auto:
        plan.extra["auto"] = True
    return plan


def test_the_approval_is_needed_at_the_start() -> None:
    plan = _approved()
    assert plan_mod.carry_out(plan.request_id)
    plan_mod.take_approved(CONV)
    assert plan_mod.carry_out(plan.request_id)  # a retry of the same run
    for gone in (
        lambda p: plan_mod.cancel_approved(lambda _: True),
        lambda p: plan_mod.supersede_chat(CHAT, None),
        lambda p: plan_mod.turn_started(CONV),
        lambda p: plan_mod.take_approved(CONV),  # the marker alone is missing
        lambda p: plan_mod.drop_approval(p.request_id),
    ):
        plan = _approved()
        gone(plan)
        assert not plan_mod.carry_out(plan.request_id)
    assert not plan_mod.carry_out("no-such-plan")


@pytest.mark.parametrize("auto", [True, False])
def test_a_stricter_mode_at_the_start(auto: bool) -> None:
    """Only for a plan nobody tapped; the run's own mode (Ask me) is no reason."""
    plan = _approved(auto=auto)
    arrival_mode.install_plan_auto_check(lambda *_: "plan")
    token = set_run_channel_id(CHAT)
    own = EngineRunOptions(permission_mode="ask", trigger_permission_mode="ask")
    try:
        with apply_run_options(own):
            assert plan_mod.carry_out(plan.request_id) is not auto
    finally:
        reset_run_channel_id(token)


@pytest.mark.parametrize(
    ("engine", "gone"),
    [
        ("codex", "withdrawn"),
        ("antigravity", "withdrawn"),
        ("codex", "overtaken"),  # #1925
        ("codex", ""),
        ("antigravity", ""),
        ("codex", "a tap, then a message"),
    ],
)
async def test_the_runners_ask_before_they_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str, gone: str
) -> None:
    """The run waited for its card or for memory, and the approval went."""
    session = THREAD if engine == "codex" else CONV
    plan = _approved(engine, session=session, auto=gone == "overtaken")
    withdrawn = gone in ("withdrawn", "overtaken")
    if gone == "withdrawn":
        plan_mod.cancel_approved(lambda _: True)
    elif gone:
        plan_mod.install_message_waiting(lambda _: True)
    spawned: list[bool] = []

    @contextlib.asynccontextmanager
    async def spawn(*_: Any, **__: Any) -> AsyncIterator[Any]:
        spawned.append(True)
        raise RuntimeError("spawned")
        yield

    monkeypatch.setattr("untether.runner.manage_subprocess", spawn)
    runner: Any = (
        gate.CodexAppServerRunner(codex_cmd="codex", extra_args=[])
        if engine == "codex"
        else AntigravityRunner(antigravity_cmd="agy")
    )
    token = set_run_context(plan_mod.approve_context(plan))
    events: list[UntetherEvent] = []
    try:
        with contextlib.suppress(RuntimeError):
            run = JsonlSubprocessRunner.run_impl(
                runner, PROMPTS[engine], ResumeToken(engine, session)
            )
            events.extend([event async for event in run])
    finally:
        reset_run_context(token)
    assert spawned == ([] if withdrawn else [True])
    if withdrawn:
        (done,) = events
        assert isinstance(done, CompletedEvent) and not done.ok
        assert "wasn't carried out" in str(done.error)
        assert ("newer message" in str(done.error)) is (gone == "overtaken")
        assert prespawn_blocked_reason(done.usage) in _PLAIN_PRESPAWN_BLOCKS


# --- the lookup -----------------------------------------------------------------


async def test_a_topics_own_mode_and_a_triggers(tmp_path: Path, codex: Any) -> None:
    topics = TopicStateStore(resolve_state_path(tmp_path / "untether.toml"))
    await topics.set_engine_override(
        CHAT, 7, "codex", EngineOverrides(permission_mode="safe")
    )
    seen: list[str | None] = []

    async def script() -> AsyncIterator[Any]:
        check = arrival_mode._OVERRULES_PLAN_AUTO
        assert check is not None
        await topics.get_engine_override(CHAT, 7, "codex")
        seen.extend([check(CHAT, 7, "codex"), check(CHAT, None, "codex")])
        token = set_run_channel_id(CHAT)
        await codex.set_mode("plan")
        seen.append(arrival_mode.plan_auto_overruled("codex"))
        own = EngineRunOptions(
            permission_mode="plan-auto", trigger_permission_mode="plan-auto"
        )
        with apply_run_options(own):
            seen.append(arrival_mode.plan_auto_overruled("codex"))
        reset_run_channel_id(token)
        return
        yield

    await codex.drive(script, topics=TelegramTopicsSettings(enabled=True, scope="main"))
    assert seen == ["safe", None, "plan", None]


# --- Claude ---------------------------------------------------------------------


@pytest.mark.parametrize("unattended", [False, True])
@pytest.mark.parametrize("now", [None, "plan", "acceptEdits", arrival_mode.CHANGING])
def test_claude_asks_when_the_chat_is_stricter(
    now: str | None, unattended: bool
) -> None:
    state, factory = _make_state_with_session(f"sess-1874-{now}")
    state.auto_approve_exit_plan_mode = state.configured_plan_mode = True
    if unattended:  # a cron without a mode of its own
        state.unattended_trigger, state.unattended_mode = "cron:x", "plan-auto"
    arrival_mode.install_plan_auto_check(lambda *_: now)
    token = set_run_channel_id(CHAT)
    request = {
        "type": "control_request",
        "request_id": f"req-1874-{now}",
        "request": {
            "subtype": "can_use_tool",
            "tool_name": "ExitPlanMode",
            "input": {"plan": "Make kiwi.txt."},
        },
    }
    try:
        events = translate_claude_event(
            _decode_event(request), title="claude", state=state, factory=factory
        )
    finally:
        reset_run_channel_id(token)
    approved = f"req-1874-{now}" in state.auto_approve_queue
    assert approved is (now is None)
    if now is None:
        assert events == []
    elif unattended:
        assert [rid for rid, _ in state.auto_deny_queue] == [f"req-1874-{now}"]
    else:
        ((card,),) = (events,)
        title = card.action.title  # type: ignore[union-attr]
        assert ("This chat is no longer in plan-auto" in title) is (
            now != arrival_mode.CHANGING
        )
        assert ("being changed" in title) is (now == arrival_mode.CHANGING)
        assert ("Plan mode resumes" in title) is (now == "plan")
        assert "Approve Plan" in str(card.action.detail)  # type: ignore[union-attr]
    # The rest of the turn is as before; the next plan is judged afresh.
    assert state.auto_approve_exit_plan_mode is True


@pytest.mark.parametrize("own_mode", [False, True])
@pytest.mark.parametrize("now", [None, "plan"])
def test_claude_writes_before_the_plan(now: str | None, own_mode: bool) -> None:
    state, factory = _make_state_with_session("sess-1874-write")
    state.auto_approve_exit_plan_mode = state.configured_plan_mode = True
    state.requested_permission_mode = "plan"
    arrival_mode.install_plan_auto_check(lambda *_: now)
    token = set_run_channel_id(CHAT)
    request = {
        "type": "control_request",
        "request_id": "req-1874-write",
        "request": {
            "subtype": "can_use_tool",
            "tool_name": "Write",
            "input": {"file_path": "/x/a.txt", "content": "x"},
            "decision_reason_type": "mode",
        },
    }
    options = EngineRunOptions(
        trigger_permission_mode="plan-auto" if own_mode else None
    )
    try:
        with apply_run_options(options):
            translate_claude_event(
                _decode_event(request), title="claude", state=state, factory=factory
            )
    finally:
        reset_run_channel_id(token)
    approved = "req-1874-write" in state.auto_approve_queue
    assert approved is (now is None or own_mode)


def test_claude_reads_a_steered_message_before_its_plan_is_approved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1822, for plan-auto too: once per message."""
    monkeypatch.setattr(claude_mod, "_unread_steers", lambda _state: {"m1"})
    state, factory = _make_state_with_session("sess-1874-steer")
    state.auto_approve_exit_plan_mode = True
    for n in (1, 2):
        request = {
            "type": "control_request",
            "request_id": f"req-steer-{n}",
            "request": {
                "subtype": "can_use_tool",
                "tool_name": "ExitPlanMode",
                "input": {"plan": "Make kiwi.txt."},
            },
        }
        translate_claude_event(
            _decode_event(request), title="claude", state=state, factory=factory
        )
    assert [rid for rid, _ in state.auto_deny_queue] == ["req-steer-1"]
    assert state.auto_approve_queue == ["req-steer-2"]


def test_a_run_without_a_chat_is_not_checked() -> None:
    arrival_mode.install_plan_auto_check(lambda *_: "plan")
    assert arrival_mode.plan_auto_overruled("claude") is None
