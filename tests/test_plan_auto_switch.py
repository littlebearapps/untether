"""#1874: plan-auto approves a plan by itself only while the chat is still in
plan-auto (or looser) at that moment. #1881: /cancel before its run starts."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

import untether.telegram.loop as telegram_loop
from tests.test_claude_control import _decode_event, _make_state_with_session
from tests.test_new_drops_queue import _msg, _texts, _wait_for
from tests.test_plan_card_order import CHAT, CONV, PROMPTS, _card, _drive, _tap
from untether import arrival_mode
from untether.events import EventFactory
from untether.model import CompletedEvent, ResumeToken, StartedEvent, UntetherEvent
from untether.runner import REVIEW_CARD_KEY, note_review_card_ref
from untether.runners import codex_app_server as gate
from untether.runners.claude import ClaudeRunner, translate_claude_event
from untether.runners.mock import MockRunner
from untether.runners.run_options import (
    EngineRunOptions,
    apply_run_options,
    get_run_options,
    overrules_plan_auto,
)
from untether.settings import TelegramTopicsSettings
from untether.telegram.chat_prefs import shared_prefs_store
from untether.telegram.commands.antigravity_plan import AntigravityPlanCommand
from untether.telegram.engine_overrides import EngineOverrides
from untether.telegram.topic_state import TopicStateStore, resolve_state_path
from untether.transport import MessageRef
from untether.utils import antigravity_plan as plan_mod
from untether.utils.paths import reset_run_channel_id, set_run_channel_id

pytestmark = pytest.mark.anyio

APPROVE = PROMPTS["codex"]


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
        ("claude", "plan-auto", None),
        ("claude", "plan", "plan"),
        ("claude", "manual", "default"),
        ("claude", "acceptEdits", "acceptEdits"),  # /planmode off
        ("claude", "bypassPermissions", None),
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
    unchecked = claude(dangerously_skip_permissions=True)
    assert overrules_plan_auto("claude", "plan", unchecked) is None


# --- Codex, through the poll loop ----------------------------------------------


class _Codex(MockRunner):
    """A plan turn that lasts until ``turn`` is set, with the real outcome."""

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


def _labels(card: dict[str, Any]) -> list[str]:
    return [b["text"] for row in card["buttons"] for b in row]


@pytest.mark.parametrize("mode", ["plan", "ask-writes", "safe"])
async def test_a_stricter_mode_while_codex_plans(codex: Any, mode: str) -> None:
    """The report: kiwi and lime were written after the switch."""

    async def script() -> AsyncIterator[Any]:
        yield _msg("plan it", 11)
        await _wait_for(lambda: codex.runner.ran)
        await codex.set_mode(mode)
        codex.runner.turn.set()
        await _wait_for(lambda: codex.runner.card)

    await codex.drive(script)
    assert codex.runner.ran == [("plan it", "plan-auto")]  # nothing carried out
    card = codex.runner.card
    if mode == "safe":
        assert _labels(card) == []
        assert "Not carried out" in card["text"] and "Safe" in card["text"]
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
@pytest.mark.parametrize("now", [None, "plan", "acceptEdits"])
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
        assert "This chat is no longer in plan-auto" in title
        assert ("Plan mode resumes" in title) is (now == "plan")
        assert "Approve Plan" in str(card.action.detail)  # type: ignore[union-attr]
    # The rest of the turn is as before; the next plan is judged afresh.
    assert state.auto_approve_exit_plan_mode is True


def test_a_run_without_a_chat_is_not_checked() -> None:
    arrival_mode.install_plan_auto_check(lambda *_: "plan")
    assert arrival_mode.plan_auto_overruled("claude") is None
