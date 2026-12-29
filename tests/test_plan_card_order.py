"""#1822: Approve carries out the plan that was approved, or nothing.

The windows between a newer message reaching the chat and its turn starting
(transcription, the forward window, its queued card, the queue, the engine's
pre-launch checks), then the approved run's own start.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from structlog.testing import capture_logs

import untether.telegram.loop as telegram_loop
from tests import test_antigravity_plan as _ap
from tests import test_codex_app_server_runner as _rt
from tests.telegram_fakes import FakeBot, FakeTransport, _empty_projects, _make_router
from tests.test_antigravity_plan import _ctx as _plan_ctx
from tests.test_antigravity_plan import (
    _Executor,
    _register,
    _replay,
    _write_plan,
)
from tests.test_codex_app_server_runner import THREAD, Fake
from tests.test_codex_app_server_turns import LiveRun, _live, _turn_done
from tests.test_new_drops_queue import CardGatedTransport, _msg, _texts, _wait_for
from untether.config import ProjectConfig, ProjectsConfig
from untether.context import RunContext
from untether.markdown import MarkdownPresenter
from untether.model import CompletedEvent, ResumeToken, StartedEvent, UntetherEvent
from untether.runner import (
    RETIRED_CARDS_KEY,
    REVIEW_CARD_KEY,
    note_review_card_ref,
    retired_cards,
)
from untether.runner_bridge import ExecBridgeConfig
from untether.runners import claude as claude_mod
from untether.runners import codex_app_server as gate
from untether.runners.mock import MockRunner
from untether.runners.run_options import EngineRunOptions, get_run_options
from untether.scheduler import ThreadScheduler
from untether.telegram import approval_originator, arrival_order
from untether.telegram.bridge import TelegramBridgeConfig
from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
from untether.telegram.chat_sessions import ChatSessionStore, resolve_sessions_path
from untether.telegram.commands.antigravity_plan import AntigravityPlanCommand
from untether.telegram.engine_overrides import EngineOverrides
from untether.telegram.types import (
    TelegramCallbackQuery,
    TelegramIncomingMessage,
    TelegramVoice,
)
from untether.transport import MessageRef
from untether.transport_runtime import TransportRuntime
from untether.utils import antigravity_plan as plan_mod
from untether.utils.paths import get_run_base_dir, get_run_sender_id

pytestmark = pytest.mark.anyio

project = _rt.project
gate_calls = _rt.gate_calls
home = _ap.home

CHAT = 123
CONV = "conv-0"
PROMPTS = {
    "codex": plan_mod.CODEX_APPROVE_PROMPT,
    "antigravity": plan_mod.APPROVE_PROMPT,
}


@pytest.fixture(autouse=True)
def _fresh():
    plan_mod._reset_for_tests()
    arrival_order._LINES.clear()
    arrival_order._ARRIVING.clear()
    yield
    plan_mod._reset_for_tests()
    gate._RUNS_BY_THREAD.clear()


class PlanRunner(MockRunner):
    """Pre-launch checks, then a turn, as the real runners order them.
    ``replan``: that prompt's turn writes a new plan."""

    def __init__(self, engine: str, *, plan_mode: bool, replan: bool) -> None:
        super().__init__(engine=engine)
        self.plan_mode, self.replan = plan_mode, replan
        self.asked: list[str] = []  # in the pre-launch checks
        self.ran: list[str] = []  # reached the engine
        self.where: list[tuple[str | None, Path | None]] = []
        self.modes: list[str | None] = []
        self.checks, self.turn = anyio.Event(), anyio.Event()
        self.checks.set()
        self.turn.set()
        self.new_plan: Any = None

    async def run(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        text = prompt.rsplit("\n", 1)[-1]
        self.asked.append(text)
        self.where.append((resume.value if resume else None, get_run_base_dir()))
        options = get_run_options()
        self.modes.append(options.permission_mode if options else None)
        await self.checks.wait()
        token = resume or ResumeToken(self.engine, "fresh")
        approved = text == PROMPTS[self.engine]
        if approved:
            assert plan_mod.take_approved(token.value) is not None
        hold = self.engine == "antigravity" and self.plan_mode and not approved
        plan_mod.turn_started(token.value, hold=hold)
        self.ran.append(text)
        try:
            yield StartedEvent(engine=self.engine, resume=token, title="t")
            await self.turn.wait()
            usage = None
            if self.replan and not approved:
                self.new_plan = _card(self.engine, "beta")
                usage = {
                    REVIEW_CARD_KEY: {
                        "id": self.new_plan.request_id,
                        "text": "beta card",
                        "buttons": plan_mod.keyboard(self.new_plan.request_id),
                    }
                }
            yield CompletedEvent(
                engine=self.engine, resume=token, ok=True, answer="ok", usage=usage
            )
        finally:
            if hold:
                plan_mod.plan_turn_ended(token.value)


def _card(engine: str, name: str = "alpha") -> Any:
    return plan_mod.register(
        engine=engine,
        conversation_id=CONV,
        name=name,
        channel_id=CHAT,
        thread_id=None,
        context=None,
        cwd=None,
        originator=CHAT,
    )


def _tap(plan: Any, action: str = "approve", n: int = 1) -> TelegramCallbackQuery:
    return TelegramCallbackQuery(
        transport="telegram",
        chat_id=CHAT,
        message_id=900,
        callback_query_id=f"q-{n}",
        data=plan_mod.callback_data(action, plan.request_id),
        sender_id=CHAT,
    )


async def _drive(
    tmp_path: Path,
    engine: str,
    script: Callable[[PlanRunner, FakeTransport], AsyncIterator[Any]],
    *,
    plan_mode: bool = True,
    replan: bool = False,
    transport: FakeTransport | None = None,
    coalesce_s: float = 0.0,
    projects: ProjectsConfig | None = None,
    **cfg_extra: Any,
) -> tuple[PlanRunner, FakeTransport]:
    state_path = tmp_path / "untether.toml"
    store = ChatSessionStore(resolve_sessions_path(state_path))
    where = RunContext(project=projects.default_project) if projects else None
    await store.set_session_resume(CHAT, None, ResumeToken(engine, CONV), context=where)
    runner = PlanRunner(engine, plan_mode=plan_mode, replan=replan)
    transport = transport or FakeTransport()
    cfg = TelegramBridgeConfig(
        bot=FakeBot(),
        runtime=TransportRuntime(
            router=_make_router(runner),
            projects=projects or _empty_projects(),
            config_path=state_path,
        ),
        chat_id=CHAT,
        startup_msg="",
        exec_cfg=ExecBridgeConfig(
            transport=transport, presenter=MarkdownPresenter(), final_notify=True
        ),
        forward_coalesce_s=coalesce_s,
        media_group_debounce_s=0.0,
        session_mode="chat",
        **cfg_extra,
    )

    async def poller(_cfg: TelegramBridgeConfig):
        async for update in script(runner, transport):
            yield update
        await anyio.sleep(0.3)  # an approved run would have started by now

    with anyio.fail_after(20):
        await telegram_loop.run_main_loop(cfg, poller)
    return runner, transport


ENGINES = ["codex", "antigravity"]
HOLD_TEXT = "still working on your last message"


def _refused(transport: FakeTransport) -> int:
    return sum(HOLD_TEXT in text for text in _texts(transport))


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("plan_mode", [True, False], ids=["plan", "plan_off"])
@pytest.mark.parametrize(
    "window", ["transcribing", "forward_window", "queued_card", "checks", "turn"]
)
async def test_a_tap_after_a_newer_message_never_approves(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    engine: str,
    plan_mode: bool,
    window: str,
) -> None:
    """The revision comes first in every window, in plan mode or not."""
    old = _card(engine)
    transport = CardGatedTransport()
    release = anyio.Event()
    if window != "queued_card":
        transport.release.set()

    async def transcribe(**_: Any) -> str:
        await release.wait()
        return "make it beta"

    monkeypatch.setattr(telegram_loop, "transcribe_voice", transcribe)

    async def script(runner: PlanRunner, _t: FakeTransport):
        if window == "checks":
            runner.checks = release
        elif window == "turn":
            runner.turn = release
        voice = TelegramVoice("v", None, None, None, {})
        yield _msg(
            "make it beta", 11, voice=voice if window == "transcribing" else None
        )
        if window == "queued_card":
            await transport.card_in_flight.wait()
        elif window == "checks":
            await _wait_for(lambda: runner.asked)
            assert runner.ran == []
        elif window == "turn":
            await _wait_for(lambda: runner.ran)
        else:
            await anyio.sleep(0.05)
        yield _tap(old)
        await anyio.sleep(0.1)
        release.set()
        transport.release.set()

    runner, _ = await _drive(
        tmp_path,
        engine,
        script,
        plan_mode=plan_mode,
        replan=plan_mode,
        transport=transport,
        coalesce_s=0.3 if window == "forward_window" else 0.0,
    )
    (ran,) = runner.ran
    assert ran.endswith("make it beta")
    retired = window == "turn" and (engine == "codex" or not plan_mode)
    assert _refused(transport) == (0 if retired else 1)
    # Once its turn started the old card is gone for good.
    assert plan_mod.claim(old.request_id, CHAT, "later")[0] in ("superseded", "closed")


@pytest.mark.parametrize("engine", ENGINES)
async def test_without_a_newer_message_the_approved_plan_runs(
    tmp_path: Path, engine: str
) -> None:
    old = _card(engine)

    async def script(runner: PlanRunner, _t: FakeTransport):
        yield _tap(old)
        await _wait_for(lambda: runner.ran)

    runner, transport = await _drive(tmp_path, engine, script)
    assert runner.ran == [PROMPTS[engine]]
    assert _refused(transport) == 0
    # Carried out once: no card of this plan is left to approve.
    assert plan_mod.claim(old.request_id, CHAT, "again")[0] == "answered"


@pytest.mark.parametrize("path", ["direct", "queued", "run anyway"])
@pytest.mark.parametrize(
    ("engine", "action"),
    [("codex", "approve"), ("codex", "a0"), ("antigravity", "approve")],
)
async def test_388_a_tap_that_starts_a_run_makes_its_run_the_tappers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    engine: str,
    action: str,
    path: str,
) -> None:
    """The run replies to the bot's card, which has no sender, so with
    ``approval_originator_only`` anyone could answer its next request."""
    old = _card(engine)
    old.originator = None  # an ``/at`` run's plan: anyone may answer it
    old.extra["options"] = ["red"]
    monkeypatch.setattr(approval_originator, "_SENDERS", OrderedDict())
    senders: list[int | None] = []
    real = PlanRunner.run

    def run(self: PlanRunner, *args: Any) -> AsyncIterator[UntetherEvent]:
        senders.append(get_run_sender_id())
        return real(self, *args)

    monkeypatch.setattr(PlanRunner, "run", run)
    spent = path == "run anyway"
    monkeypatch.setattr(
        "untether.budget_gate.daily_gate", lambda _: (9.0, 5.0) if spent else None
    )

    done, enqueue = anyio.Event(), ThreadScheduler.enqueue

    async def behind_a_run(self: ThreadScheduler, job: Any) -> None:
        await self.note_thread_known(job.resume_token, done)
        await enqueue(self, job)

    if path == "queued":
        monkeypatch.setattr(ThreadScheduler, "enqueue", behind_a_run)

    async def script(runner: PlanRunner, transport: FakeTransport):
        yield replace(_tap(old, action), sender_id=77)
        if path == "queued":
            await _wait_for(lambda: old.status != "pending")
            await anyio.sleep(0.05)
            assert runner.ran == []
            done.set()
        elif path == "run anyway":
            await _wait_for(lambda: "Run anyway" in str(transport.send_calls))
            button = transport.send_calls[-1]["message"].extra["reply_markup"]
            data = button["inline_keyboard"][0][0]["callback_data"]
            yield replace(_tap(old), data=data, sender_id=88, message_id=901)
        await _wait_for(lambda: runner.ran)

    runner, _ = await _drive(
        tmp_path, engine, script, approval_originator_only=True, plan_mode=False
    )
    assert runner.ran == ["red" if action == "a0" else PROMPTS[engine]]
    assert senders == [77]


async def test_an_antigravity_turn_with_no_new_plan_gives_the_card_back(
    tmp_path: Path,
) -> None:
    """#1299 still holds: a question about the plan doesn't use it up."""
    old = _card("antigravity")

    async def script(runner: PlanRunner, _t: FakeTransport):
        yield _msg("why that way?", 11)
        await _wait_for(lambda: runner.ran)
        await _wait_for(lambda: not plan_mod.on_hold(old))
        yield _tap(old)
        await _wait_for(lambda: len(runner.ran) == 2)

    runner, _ = await _drive(tmp_path, "antigravity", script)
    assert runner.ran == ["why that way?", PROMPTS["antigravity"]]


async def test_a_second_queued_message_keeps_the_card_on_hold(tmp_path: Path) -> None:
    """The first plan turn ends with no new plan while another message waits."""
    old = _card("antigravity")

    async def script(runner: PlanRunner, transport: FakeTransport):
        runner.turn = first_turn = anyio.Event()
        yield _msg("why?", 11)
        await _wait_for(lambda: runner.ran)
        yield _msg("make it beta", 12)
        await _wait_for(lambda: sum("queued" in t for t in _texts(transport)) >= 2)
        runner.checks = anyio.Event()
        first_turn.set()
        for n in range(20):  # at every point of the hand-over
            if len(runner.asked) == 2 and n > 10:
                break
            assert plan_mod.on_hold(old)
            await anyio.sleep(0.01)
        yield _tap(old)
        await anyio.sleep(0.05)
        runner.checks.set()

    runner, transport = await _drive(tmp_path, "antigravity", script)
    assert runner.ran == ["why?", "make it beta"]
    assert _refused(transport) == 1


@pytest.mark.parametrize("engine", ENGINES)
async def test_a_message_dropped_before_its_run_gives_the_card_back(
    tmp_path: Path, engine: str
) -> None:
    old = _card(engine)
    transport = CardGatedTransport()

    async def script(runner: PlanRunner, _t: FakeTransport):
        yield _msg("make it beta", 11)
        await transport.card_in_flight.wait()
        assert plan_mod.on_hold(old)
        yield _msg("/cancel", 12)
        await anyio.sleep(0.05)
        transport.release.set()
        await _wait_for(lambda: not plan_mod.on_hold(old))
        yield _tap(old)
        await _wait_for(lambda: runner.ran)

    runner, _ = await _drive(tmp_path, engine, script, transport=transport)
    assert runner.ran == [PROMPTS[engine]]


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("window", ["setting", "queued_card", "notice", "steer"])
async def test_a_dropped_message_stops_holding_the_card_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str, window: str
) -> None:
    """Live: /cancel dropped the revision, but Approve was refused until the
    setting in front of it, its queued card or its own notice was through.
    ``steer``: it may already be on its way into a run, so it still counts."""
    old = _card(engine)
    transport = CardGatedTransport()
    if window != "queued_card":
        transport.release.set()
    reached, release = anyio.Event(), anyio.Event()

    async def block(*_: Any, **__: Any) -> None:
        reached.set()
        await release.wait()

    if window == "steer":

        async def steer(*_: Any, **__: Any) -> bool:
            await block()
            return False

        monkeypatch.setattr(telegram_loop, "maybe_steer", steer)
    elif window != "queued_card":
        set_context = ChatPrefsStore.set_context

        async def slow(self: Any, *args: Any) -> None:
            if window == "setting":
                await block()
            else:
                await anyio.sleep(0.1)
            await set_context(self, *args)

        monkeypatch.setattr(ChatPrefsStore, "set_context", slow)
    if window == "notice":
        send = transport.send

        async def slow_notice(**kw: Any) -> Any:
            if "Dropped 1 message" in kw["message"].text:
                await block()
            return await send(**kw)

        monkeypatch.setattr(transport, "send", slow_notice)

    async def script(runner: PlanRunner, _t: FakeTransport):
        if window in ("setting", "notice"):
            yield _msg("/ctx set main", 10)
        if window == "setting":
            await reached.wait()
        yield _msg("make it beta", 11)
        if window == "queued_card":
            await transport.card_in_flight.wait()
        elif window == "steer":
            await reached.wait()
        else:
            await anyio.sleep(0.05)
        assert plan_mod.on_hold(old)
        yield _msg("/cancel", 12)
        if window == "notice":
            await reached.wait()
        await anyio.sleep(0.05)
        assert plan_mod.on_hold(old) is (window == "steer")
        if window == "setting":  # another one still waits in the same line
            yield _msg("make it gamma", 13)
            await anyio.sleep(0.05)
            assert plan_mod.on_hold(old)
            yield _msg("/cancel", 14)
            await anyio.sleep(0.05)
        if window != "steer":
            yield _tap(old)
            await _wait_for(lambda: runner.ran or runner.asked)
        release.set()
        transport.release.set()

    runner, _ = await _drive(
        tmp_path,
        engine,
        script,
        transport=transport,
        projects=_two_projects(tmp_path),
    )
    assert runner.ran == ([] if window == "steer" else [PROMPTS[engine]])


async def test_another_chats_message_does_not_hold_the_card() -> None:
    old = _card("codex")
    plan_mod.install_message_waiting(
        lambda p: arrival_order.message_waiting(p.channel_id, None)
    )
    placed = arrival_order.arrive(CHAT + 1, None)
    assert not plan_mod.on_hold(old)
    here = arrival_order.arrive(CHAT, 7)
    assert plan_mod.on_hold(old)
    here()
    placed()
    assert not plan_mod.on_hold(old)


@pytest.mark.parametrize("engine", ENGINES)
async def test_the_approved_run_checks_the_plan_again_when_it_starts(
    tmp_path: Path, engine: str
) -> None:
    """Approved while a run that nothing announced works on the conversation
    (say, a turn the engine started itself); it then writes a newer plan."""
    old = _card(engine)
    note_review_card_ref(old.request_id, MessageRef(CHAT, 900))
    approved = anyio.Event()

    async def script(runner: PlanRunner, transport: FakeTransport):
        runner.turn = anyio.Event()
        yield _msg("go", 11)
        await _wait_for(lambda: runner.ran)
        # The tap was let through (the hold is what normally stops it).
        plan_mod._PLANNING.clear()
        old.status = "pending"
        yield _tap(old)
        await _wait_for(lambda: old.status == "approve")
        approved.set()
        runner.turn.set()
        await _wait_for(
            lambda: any("wasn't carried out" in t for t in _texts(transport))
        )

    with capture_logs() as logs:
        runner, transport = await _drive(tmp_path, engine, script, replan=True)
    assert approved.is_set()
    assert runner.ran == ["go"]  # neither plan was carried out
    assert old.status == "outdated"
    (event,) = [e for e in logs if e["event"] == "antigravity.plan.approval_outdated"]
    assert event["newer"] == runner.new_plan.request_id
    (said,) = [
        c for c in transport.send_calls if "wasn't carried out" in c["message"].text
    ]
    assert "newer plan" in said["message"].text
    (card,) = [
        c["message"].text
        for c in transport.edit_calls
        if c["ref"] == MessageRef(CHAT, 900) and "not carried out" in c["message"].text
    ]
    assert "nothing was changed" in card
    # The newer plan can still be approved.
    assert plan_mod.claim(runner.new_plan.request_id, CHAT, "t")[0] == "ok"


# ── #1829: a plan from another conversation than the chat's ─────────────────


def _two_projects(tmp_path: Path) -> ProjectsConfig:
    projects = {}
    for alias in ("main", "side"):
        (tmp_path / alias).mkdir()
        projects[alias] = ProjectConfig(
            alias=alias, path=tmp_path / alias, worktrees_dir=Path(".worktrees")
        )
    return ProjectsConfig(projects=projects, default_project="main")


def _side_card(engine: str, message_id: int = 900) -> Any:
    plan = plan_mod.register(
        engine=engine,
        conversation_id="side-conv",
        name="alpha",
        channel_id=CHAT,
        thread_id=None,
        context=RunContext(project="side"),
        cwd=None,
        originator=CHAT,
    )
    plan_mod.note_card_message(plan.request_id, message_id)
    return plan


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("how", ["next_message", "reply_to_card"])
async def test_1829_discussing_a_side_plan_stays_in_its_conversation(
    tmp_path: Path, engine: str, how: str
) -> None:
    plan = _side_card(engine)

    async def script(runner: PlanRunner, _t: FakeTransport):
        if how == "next_message":
            yield _tap(plan, "discuss")
            await _wait_for(lambda: plan.status == "discuss")
        yield _msg(
            "use beta",
            11,
            reply_to_message_id=900 if how == "reply_to_card" else None,
        )
        await _wait_for(lambda: len(runner.ran) == 1)
        # One message only: the chat's own conversation is untouched.
        yield _msg("back to the main work", 12)
        await _wait_for(lambda: len(runner.ran) == 2)

    runner, _ = await _drive(tmp_path, engine, script, projects=_two_projects(tmp_path))
    assert runner.where == [
        ("side-conv", tmp_path / "side"),
        (CONV, tmp_path / "main"),
    ]


async def test_1829_other_messages_keep_their_own_route(tmp_path: Path) -> None:
    """No Let's discuss, a denied plan, or a project named in the message."""
    plan = _side_card("codex")

    async def script(runner: PlanRunner, _t: FakeTransport):
        yield _msg("hello", 11)
        await _wait_for(lambda: len(runner.ran) == 1)
        yield _tap(plan, "discuss")
        await _wait_for(lambda: plan.status == "discuss")
        yield _msg("/main do this", 12)
        await _wait_for(lambda: len(runner.ran) == 2)
        yield _tap(plan, "deny", n=2)
        await _wait_for(lambda: plan.status == "deny")
        yield _msg("and now?", 13)
        await _wait_for(lambda: len(runner.ran) == 3)

    runner, _ = await _drive(
        tmp_path, "codex", script, projects=_two_projects(tmp_path)
    )
    assert [conv for conv, _ in runner.where] == [CONV, CONV, CONV]


async def test_1829_lets_discuss_belongs_to_the_tapper_and_topic() -> None:
    plan = _side_card("codex")
    plan_mod.resolve(plan.request_id, "discuss")  # nobody known: normal route
    assert plan_mod.reply_plan(CHAT, None, CHAT, None) is None
    assert plan_mod.reply_plan(CHAT, None, None, None) is None
    plan_mod.resolve(plan.request_id, "discuss", tapped_by=CHAT)
    assert plan_mod.reply_plan(CHAT, None, 999, None) is None
    assert plan_mod.reply_plan(CHAT + 1, None, CHAT, None) is None
    assert plan_mod.reply_plan(CHAT, None, CHAT, lambda t: t == 7) is None
    assert plan_mod.reply_plan(CHAT, None, CHAT, None) is plan
    assert plan_mod.reply_plan(CHAT, None, CHAT, None) is None  # once
    # A reply elsewhere is a change of conversation: it uses the tap up.
    plan_mod.resolve(plan.request_id, "discuss", tapped_by=CHAT)
    assert plan_mod.reply_plan(CHAT, 11, CHAT, None) is None
    assert plan_mod.reply_plan(CHAT, None, CHAT, None) is None


ANN, BOB = 501, 502
LISTS: list[dict[str, Any]] = [
    {},
    {"approver_user_ids": (ANN,)},
    {"approval_originator_only": True},
]


def _by(user: int, update: Any) -> Any:
    extra = (
        {"chat_type": "group"} if isinstance(update, TelegramIncomingMessage) else {}
    )
    return replace(update, sender_id=user, **extra)


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("lists", LISTS, ids=["unset", "approvers", "originator"])
async def test_1829_in_a_group_only_the_tapper_discusses(
    tmp_path: Path, engine: str, lists: dict[str, Any]
) -> None:
    """Ann taps Let's discuss; Bob's next message is his own business."""
    plan = _side_card(engine)
    plan.originator = ANN

    async def script(runner: PlanRunner, _t: FakeTransport):
        yield _by(ANN, _tap(plan, "discuss"))
        await _wait_for(lambda: plan.status == "discuss")
        yield _by(BOB, _msg("something else", 11))
        await _wait_for(lambda: len(runner.ran) == 1)
        yield _by(ANN, _msg("use beta", 12))
        await _wait_for(lambda: len(runner.ran) == 2)

    runner, _ = await _drive(
        tmp_path,
        engine,
        script,
        projects=_two_projects(tmp_path),
        allowed_user_ids=(ANN, BOB),
        **lists,
    )
    assert runner.ran == ["something else", "use beta"]
    bobs, anns = runner.where
    assert bobs == (None, tmp_path / "main")  # his own (new) session
    assert anns == ("side-conv", tmp_path / "side")


async def test_1829_the_tapper_need_not_have_started_the_plan(tmp_path: Path) -> None:
    """Without the lists anyone allowed may tap: the tap decides, not who
    started the run."""
    plan = _side_card("codex")
    plan.originator = ANN

    async def script(runner: PlanRunner, _t: FakeTransport):
        yield _by(BOB, _tap(plan, "discuss"))
        await _wait_for(lambda: plan.status == "discuss")
        yield _by(ANN, _msg("mine", 11))
        await _wait_for(lambda: len(runner.ran) == 1)
        yield _by(BOB, _msg("use beta", 12))
        await _wait_for(lambda: len(runner.ran) == 2)

    runner, _ = await _drive(
        tmp_path,
        "codex",
        script,
        projects=_two_projects(tmp_path),
        allowed_user_ids=(ANN, BOB),
    )
    assert [conv for conv, _ in runner.where] == [None, "side-conv"]


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("lists", LISTS, ids=["unset", "approvers", "originator"])
async def test_1829_a_reply_to_the_card_is_a_prompt_never_an_approval(
    tmp_path: Path, engine: str, lists: dict[str, Any]
) -> None:
    """Bob, who may not answer the card, can prompt that conversation, as he
    can by replying to the plan's final. Even the approve prompt, typed, runs
    in the chat's own mode, and his taps stay refused."""
    plan = _side_card(engine)
    plan.originator = ANN
    prefs = ChatPrefsStore(resolve_prefs_path(tmp_path / "untether.toml"))
    await prefs.set_engine_override(
        CHAT, engine, EngineOverrides(permission_mode="plan")
    )

    async def script(runner: PlanRunner, _t: FakeTransport):
        if lists:
            for n, action in enumerate(("approve", "deny", "discuss")):
                yield _by(BOB, _tap(plan, action, n=n))
            await anyio.sleep(0.1)
            assert plan.status == "pending" and runner.asked == []
        text = f"{PROMPTS[engine]} please"
        yield _by(BOB, _msg(text, 11, reply_to_message_id=900))
        await _wait_for(lambda: runner.ran)

    runner, _ = await _drive(
        tmp_path,
        engine,
        script,
        projects=_two_projects(tmp_path),
        allowed_user_ids=(ANN, BOB),
        **lists,
    )
    assert runner.where == [("side-conv", tmp_path / "side")]
    assert runner.modes == ["plan"]  # not the approved run's mode
    assert plan.status != "approve" and plan_mod.take_approved("side-conv") is None


async def test_1829_the_bridge_records_where_the_card_landed() -> None:
    from untether.runner_bridge import _note_review_card_sent

    plan = _card("codex")
    await _note_review_card_sent(FakeTransport(), plan.request_id, MessageRef(CHAT, 77))
    assert plan_mod.reply_plan(CHAT, 77, None, None) is plan


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(
    "change", ["/ctx set main", "/ctx clear", "/new", "/agent set {engine}", "reply"]
)
async def test_1829_a_change_of_project_or_conversation_ends_lets_discuss(
    tmp_path: Path, engine: str, change: str
) -> None:
    plan = _side_card(engine)

    async def script(runner: PlanRunner, transport: FakeTransport):
        yield _tap(plan, "discuss")
        await _wait_for(lambda: plan.status == "discuss")
        if change == "reply":  # to another conversation's final
            other = f"`codex resume {CONV}`" if engine == "codex" else None
            yield replace(
                _msg("carry on there", 11, reply_to_message_id=77),
                reply_to_text=other or "an older message",
            )
            await _wait_for(lambda: runner.ran)
        else:
            yield _msg(change.format(engine=engine), 11)
            # Sent straight after, while the command is still landing.
        yield _msg("delete the old files", 12)
        await _wait_for(lambda: len(runner.ran) == (2 if change == "reply" else 1))
        # The card itself can still be replied to.
        if change != "/new":
            yield _msg("use beta", 13, reply_to_message_id=900)
            await _wait_for(lambda: runner.ran[-1] == "use beta")

    runner, _ = await _drive(tmp_path, engine, script, projects=_two_projects(tmp_path))
    at = runner.ran.index("delete the old files")
    conversation, folder = runner.where[at]
    assert conversation != "side-conv" and folder == tmp_path / "main"
    if change != "/new":
        assert runner.where[-1] == ("side-conv", tmp_path / "side")


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("change", ["mode", "model"])
async def test_1829_another_permission_mode_ends_lets_discuss(
    tmp_path: Path, engine: str, change: str
) -> None:
    """Else a chat now in Workspace would edit the plan's project."""
    plan = _side_card(engine)
    prefs = ChatPrefsStore(resolve_prefs_path(tmp_path / "untether.toml"))
    await prefs.set_engine_override(
        CHAT, engine, EngineOverrides(permission_mode="plan")
    )

    async def script(runner: PlanRunner, transport: FakeTransport):
        yield _tap(plan, "discuss")
        await _wait_for(lambda: plan.status == "discuss")
        other = "claude" if engine == "codex" else "codex"
        await prefs.set_engine_override(
            CHAT, other, EngineOverrides(permission_mode="plan")
        )  # another engine's mode is no reason
        if change == "mode":
            yield _msg("/planmode off", 11)
        else:
            await prefs.set_engine_override(
                CHAT, engine, EngineOverrides(permission_mode="plan", model="m")
            )
        yield _msg("delete the old files", 12)
        await _wait_for(lambda: runner.ran)

    runner, _ = await _drive(tmp_path, engine, script, projects=_two_projects(tmp_path))
    if change == "mode":
        assert runner.where == [(CONV, tmp_path / "main")]
        assert runner.modes != ["plan"]
    else:
        assert runner.where == [("side-conv", tmp_path / "side")]
        assert runner.modes == ["plan"]


async def test_1829_the_latest_lets_discuss_tap_wins() -> None:
    first, second = (_register(cid=c, channel=CHAT) for c in ("one", "two"))
    for plan in (second, first):  # not the order they were posted in
        assert plan_mod.claim(plan.request_id, CHAT, "t")[0] == "ok"
        plan_mod.resolve(plan.request_id, "discuss", tapped_by=CHAT)
    assert plan_mod.reply_plan(CHAT, None, CHAT, None) is first
    assert plan_mod.reply_plan(CHAT, None, CHAT, None) is None


async def test_1829_new_beats_a_lets_discuss_tap_on_its_way() -> None:
    plan = _side_card("codex")
    assert plan_mod.claim(plan.request_id, CHAT, "q-1")[0] == "ok"
    plan_mod.supersede_chat(CHAT, None)
    executor = _Executor()
    ctx = _plan_ctx("discuss", plan.request_id, executor=executor, channel=CHAT)
    ctx.message = MessageRef(CHAT, 900, sender_id=CHAT)
    await AntigravityPlanCommand().handle(ctx)
    assert plan_mod.reply_plan(CHAT, None, CHAT, None) is None
    ((_, card),) = executor.edits
    assert "No longer current" in card.text


@pytest.mark.parametrize("topic", ["side", "main"])
async def test_1829_a_side_plan_leaves_the_topics_own_session(
    tmp_path: Path, topic: str
) -> None:
    from untether.settings import TelegramTopicsSettings
    from untether.telegram.topic_state import TopicStateStore, resolve_state_path

    plan = _side_card("codex")
    plan.thread_id = 7
    store = TopicStateStore(resolve_state_path(tmp_path / "untether.toml"))
    await store.set_context(CHAT, 7, RunContext(project=topic))
    await store.set_session_resume(CHAT, 7, ResumeToken("codex", "own-conv"))

    async def script(runner: PlanRunner, _t: FakeTransport):
        for n, reply_to in ((11, 900), (12, None)):
            yield replace(
                _msg(f"text {n}", n, reply_to_message_id=reply_to),
                thread_id=7,
                chat_type="supergroup",
                is_forum=True,
            )
            await _wait_for(lambda n=n: len(runner.ran) == n - 10)

    runner, _ = await _drive(
        tmp_path,
        "codex",
        script,
        projects=_two_projects(tmp_path),
        topics=TelegramTopicsSettings(enabled=True, scope="main"),
    )
    assert runner.where[0] == ("side-conv", tmp_path / "side")
    # In the plan's own project the topic carries on there.
    own = "own-conv" if topic == "main" else "side-conv"
    assert runner.where[1] == (own, tmp_path / topic)


async def test_1829_another_topics_project_leaves_the_discussion_alone() -> None:
    plan = _side_card("codex")
    plan.thread_id = 7
    plan_mod.resolve(plan.request_id, "discuss", tapped_by=CHAT)
    plan_mod.end_discussion(CHAT, 8)
    plan_mod.end_discussion(CHAT + 1)
    assert plan.extra["discussed_by"] == CHAT
    plan_mod.end_discussion(CHAT, 7)
    assert "discussed_by" not in plan.extra


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("new", [True, False])
async def test_new_stops_an_approve_that_is_still_looking_up_the_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str, new: bool
) -> None:
    from untether.telegram.commands import antigravity_plan as command

    plan = _card(engine)
    plan.context = RunContext(project="main")
    plan.cwd = str(tmp_path / "main")
    looking, go = anyio.Event(), anyio.Event()
    real = anyio.to_thread.run_sync

    async def slow(fn: Any, *args: Any, **kwargs: Any) -> Any:
        if getattr(fn, "__name__", "") == "resolve_run_cwd" and not go.is_set():
            looking.set()
            await go.wait()
        return await real(fn, *args, **kwargs)

    monkeypatch.setattr(command.anyio.to_thread, "run_sync", slow)

    async def script(runner: PlanRunner, transport: FakeTransport):
        yield _tap(plan)
        await looking.wait()
        if new:
            yield _msg("/new", 11)
            await _wait_for(lambda: any("clear" in t for t in _texts(transport)))
        go.set()
        await anyio.sleep(0.2)

    runner, transport = await _drive(
        tmp_path, engine, script, projects=_two_projects(tmp_path)
    )
    assert runner.ran == ([] if new else [PROMPTS[engine]])
    assert any("wasn't carried out" in t for t in _texts(transport)) is new


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("when", ["at_once", "recorded", "checks", "never"])
@pytest.mark.parametrize("slow_edit", [False, True])
async def test_the_card_says_when_an_approved_run_was_dropped(
    tmp_path: Path, engine: str, when: str, slow_edit: bool
) -> None:
    """Live: Approve, /new in the same second, nothing ran, and the card said
    "is carrying it out"."""
    plan = _card(engine)
    note_review_card_ref(plan.request_id, MessageRef(CHAT, 900))

    class Slow(FakeTransport):
        async def edit(self, **kw: Any) -> Any:
            if slow_edit and kw["ref"].message_id == 900:
                await anyio.sleep(0.05)
            return await super().edit(**kw)

    async def script(runner: PlanRunner, transport: FakeTransport):
        if when == "checks":
            runner.checks = anyio.Event()
        yield _tap(plan)
        if when == "recorded":
            await _wait_for(lambda: plan.status == "approve")
        elif when == "checks":
            await _wait_for(lambda: runner.asked)
        if when != "never":
            yield _msg("/new", 11)
            await _wait_for(lambda: any("clear" in t for t in _texts(transport)))
        await anyio.sleep(0.2)

    runner, transport = await _drive(tmp_path, engine, script, transport=Slow())
    last = [
        c["message"].text for c in transport.edit_calls if c["ref"].message_id == 900
    ][-1]
    carried_out = "is carrying it out" in last
    assert carried_out is bool(runner.ran)
    assert carried_out or "not carried out" in last
    if when == "never":
        assert carried_out


async def test_a_plan_that_was_cut_cannot_be_approved(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_antigravity_plan import _lines

    _write_plan(home)
    cards = []
    for limit in (20, plan_mod.PLAN_BODY_CHARS):
        monkeypatch.setattr(plan_mod, "PLAN_BODY_CHARS", limit)
        events, _ = _replay(
            _lines("context_turn"), options=EngineRunOptions(permission_mode="plan")
        )
        done = next(e for e in events if isinstance(e, CompletedEvent))
        cards.append(done.usage[REVIEW_CARD_KEY])
    cut, whole = (
        [b["callback_data"].split(":")[1] for row in card["buttons"] for b in row]
        for card in cards
    )
    assert cut == ["deny", "discuss"] and whole == ["approve", "deny", "discuss"]
    assert "too long" in cards[0]["text"] and "too long" not in cards[1]["text"]


async def test_an_approve_on_a_cut_plan_runs_nothing() -> None:
    plan = _register()
    plan.extra["cut"] = True
    executor = _Executor()
    result = await AntigravityPlanCommand().handle(
        _plan_ctx("approve", plan.request_id, executor=executor)
    )
    assert result is not None and "wasn't shown in full" in result.text
    assert executor.enqueued == [] and executor.edits == []
    assert plan_mod.claim(plan.request_id, 4242, "t")[0] == "ok"  # Deny still works


# ── the store ───────────────────────────────────────────────────────────────


def _approve(plan: Any) -> str:
    plan_mod.resolve(plan.request_id, "approve")
    assert plan_mod.approve_context(plan).approved_plan == plan.request_id
    return plan.request_id


async def test_an_approval_stands_only_until_the_next_turn_or_plan() -> None:
    rid = _approve(_card("codex"))
    assert plan_mod.approval_stands(rid)
    plan_mod.turn_started(CONV)
    assert not plan_mod.approval_stands(rid)
    rid = _approve(_card("codex"))
    newer = _card("codex", "beta")
    assert not plan_mod.approval_stands(rid)
    assert plan_mod.drop_approval(rid)[1] is newer
    rid = _approve(newer)
    plan_mod.supersede_chat(CHAT, None)  # /new
    assert not plan_mod.approval_stands(rid)


async def test_an_approve_overtaken_by_a_turn_never_arms(tmp_path: Path) -> None:
    """The tap is claimed, then a turn starts before the Approve is recorded."""
    plan = _card("codex")
    assert plan_mod.claim(plan.request_id, CHAT, "tap")[0] == "ok"
    plan_mod.turn_started(CONV)
    assert not plan_mod.approval_stands(_approve(plan))
    # A claim that is given back is retired too.
    plan = _card("codex")
    plan_mod.claim(plan.request_id, CHAT, "tap")
    plan_mod.turn_started(CONV)
    plan_mod.release("tap")
    assert plan_mod.claim(plan.request_id, CHAT, "tap-2")[0] == "superseded"


async def test_an_edited_plan_file_is_not_the_approved_plan(home: Path) -> None:
    """agy reuses ``implementation_plan.md``: the name says nothing."""
    path = _write_plan(home)
    found = plan_mod.find_plan(path.parent.name, [str(path)])
    assert found is not None
    plan = _register(cid=path.parent.name, name=found.name, digest=found.digest)
    rid = _approve(plan)
    assert plan_mod.approval_stands(rid)
    path.write_text(path.read_text() + "\n- also delete everything")
    assert not plan_mod.approval_stands(rid)
    path.unlink()
    assert not plan_mod.approval_stands(rid)


async def test_an_answered_question_keeps_no_plan_id() -> None:
    """#1688: a question asked by the approved run resumes the thread with the
    tapped answer; that run carries out no plan."""
    ctx = plan_mod.approve_context(_card("codex"))
    asked = plan_mod.register(
        engine="codex",
        conversation_id=CONV,
        name="q",
        channel_id=CHAT,
        thread_id=None,
        context=ctx,
        cwd=None,
        originator=None,
    )
    assert asked.context is not None and asked.context.approved_plan is None


async def test_a_refused_run_lifts_the_hold() -> None:
    old = _card("antigravity")
    token = ResumeToken("antigravity", CONV)
    with plan_mod.run_starting(token, CHAT):
        assert plan_mod.claim(old.request_id, CHAT, "t")[0] == "planning"
    assert plan_mod.claim(old.request_id, CHAT, "t")[0] == "ok"


async def test_a_continue_holds_the_chats_cards_until_its_conversation_is_known() -> (
    None
):
    from untether.utils.paths import reset_run_channel_id, set_run_channel_id

    old = _card("codex")
    token = ResumeToken("codex", "", is_continue=True)
    with plan_mod.run_starting(token, CHAT):
        assert plan_mod.on_hold(old)
        chat = set_run_channel_id(CHAT)
        try:
            plan_mod.turn_started("another-thread")
        finally:
            reset_run_channel_id(chat)
        assert not plan_mod.on_hold(old)
    with plan_mod.run_starting(token, CHAT + 1):
        assert not plan_mod.on_hold(old)


async def test_1925_a_continue_in_another_topic_holds_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It took back the plan that had just approved itself in this one."""
    held, go_on = anyio.Event(), anyio.Event()

    async def gated(*_: Any, **__: Any) -> None:
        held.set()
        await go_on.wait()

    monkeypatch.setattr(telegram_loop, "run_engine", gated)
    seen: list[list[bool]] = []

    async def script(_runner: PlanRunner, _transport: FakeTransport):
        here, there = _card("codex"), _card("codex")
        here.thread_id, there.thread_id = 7, 8
        topic = {"thread_id": 8, "is_topic_message": True, "is_forum": True}

        def look() -> None:
            seen.append([plan_mod.on_hold(plan) for plan in (here, there)])

        yield replace(_msg("/continue go", 11), chat_type="supergroup", **topic)
        await held.wait()  # it is starting
        look()
        plan_mod._STARTING.clear()
        yield replace(_msg("/continue go", 12), chat_type="supergroup", **topic)
        await anyio.sleep(0.2)  # it is queued behind the first
        look()
        go_on.set()

    await _drive(tmp_path, "codex", script)
    assert seen == [[False, True], [False, True]]


async def test_the_approved_run_is_queued_before_the_card_is_edited() -> None:
    """An edit can wait seconds on Telegram; a message sent meanwhile would
    otherwise get in front of the approved run."""
    order: list[str] = []

    class Ordered(_Executor):
        async def edit(self, ref: Any, message: Any) -> Any:
            order.append("edit")
            return await super().edit(ref, message)

        async def enqueue_resume(self, prompt: str, resume: Any, **kw: Any) -> None:
            order.append("enqueue")

    plan = _register()
    await AntigravityPlanCommand().handle(
        _plan_ctx("approve", plan.request_id, executor=Ordered())
    )
    assert order == ["enqueue", "edit"]


async def test_the_hold_toast_names_the_engine() -> None:
    plan = _card("codex")
    with plan_mod.run_starting(ResumeToken("codex", CONV), CHAT):
        toast = AntigravityPlanCommand.early_answer_toast(
            f"approve:{plan.request_id}", channel_id=CHAT, claim_owner="q"
        )
    assert toast == "Codex is still working on your last message"


async def test_a_card_names_a_newer_plan_only_once_there_is_one() -> None:
    old = _card("codex")
    plan_mod.turn_started(CONV)
    assert plan_mod.claim(old.request_id, CHAT, "t")[0] == "closed"
    old = _card("codex")
    _card("codex", "beta")
    assert plan_mod.claim(old.request_id, CHAT, "t")[0] == "superseded"


# ── the runners ─────────────────────────────────────────────────────────────


async def test_codex_warm_followup_retires_the_card_before_it_is_written(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    fake = Fake(tmp_path)
    seen: list[str] = []

    async def body(run: LiveRun) -> None:
        plan = plan_mod.register(
            engine="codex",
            conversation_id=THREAD,
            name="alpha",
            channel_id=CHAT,
            thread_id=None,
            context=None,
            cwd=None,
            originator=None,
        )
        real = run.state.peer.submit

        async def submit(method: str, *args: Any, **kw: Any) -> Any:
            if method == "turn/start":
                seen.append(plan_mod.claim(plan.request_id, CHAT, "t")[0])
            return await real(method, *args, **kw)

        run.state.peer.submit = submit
        assert await gate.start_followup(run.state, "beta", command_uuid="f1") == (
            "started"
        )
        assert plan_mod.claim(plan.request_id, CHAT, "t")[0] == "closed"
        await run.until(_turn_done(2))
        (done,) = [e for e in run.events if _turn_done(2)(e)]
        assert [i["id"] for i in done.usage[RETIRED_CARDS_KEY]] == [plan.request_id]

    await _live(fake, body)
    assert seen == ["planning"]  # on hold until its turn starts


async def test_a_codex_followup_that_never_starts_gives_the_card_back(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    fake = Fake(tmp_path, followup={"error": "thread is busy"})

    async def body(run: LiveRun) -> None:
        plan = plan_mod.register(
            engine="codex",
            conversation_id=THREAD,
            name="alpha",
            channel_id=CHAT,
            thread_id=None,
            context=None,
            cwd=None,
            originator=None,
        )
        assert await gate.start_followup(run.state, "x", command_uuid="f1") == "refused"
        assert plan_mod.claim(plan.request_id, CHAT, "t")[0] == "ok"
        plan_mod.release("t")
        # Not one that /new closed.
        plan_mod.supersede_chat(CHAT, None)
        await gate.start_followup(run.state, "y", command_uuid="f2")
        assert plan_mod.claim(plan.request_id, CHAT, "t")[0] == "superseded"

    await _live(fake, body)


async def test_antigravity_warm_followup_retires_the_card_before_it_is_written() -> (
    None
):
    from untether.runners.antigravity import AntigravityRunner

    runner = AntigravityRunner(antigravity_cmd="agy")
    state = runner.new_state("x", None)
    old = _card("antigravity")
    seen: list[str] = []

    class Stdin:
        async def send(self, _data: bytes) -> None:
            seen.append(plan_mod.claim(old.request_id, CHAT, "t")[0])

    state.warm, state.session_id = True, CONV
    state.warm_proc = SimpleNamespace(stdin=Stdin(), returncode=None)
    assert await runner.send_followup(state, "beta", command_uuid="u") == "written"
    assert seen == ["closed"]  # no newer plan yet
    assert state.superseded_cards == [old.request_id]


async def test_antigravity_workspace_turn_retires_the_plan_card(home: Path) -> None:
    """Route 2 of the issue: the revision came after ``/planmode off``."""
    from tests.test_antigravity_plan import CID, _lines

    old = _register()
    events, _ = _replay(
        _lines("context_resume"),
        options=EngineRunOptions(permission_mode="workspace"),
        resume=ResumeToken("antigravity", CID),
    )
    assert plan_mod.claim(old.request_id, 4242, "t")[0] == "closed"
    done = next(e for e in events if isinstance(e, CompletedEvent))
    ((rid, text),) = retired_cards(done.usage)
    assert rid == old.request_id and "No longer current" in text


# ── Claude: a message never slips in behind the plan card ───────────────────


@pytest.mark.parametrize("card", ["ExitPlanMode", "outline"])
@pytest.mark.parametrize("override", [None, "steer"])
async def test_claude_message_queues_while_a_plan_waits(
    card: str, override: str | None
) -> None:
    from tests import test_steer_followup as sf
    from untether.interactive.registry import register

    _live_session, pipe = sf._install()
    rid = "req-plan" if card == "ExitPlanMode" else f"da:{sf.SID}"
    register(
        rid,
        session_key=sf.SID,
        tool_name="ExitPlanMode" if card == "ExitPlanMode" else None,
    )
    try:
        cfg = sf._cfg("steer")
        for _ in range(2):  # said every time, not once per run
            assert await sf._steer(cfg, override=override) is False
        assert pipe.sent == []
        texts = sf._texts(cfg)
        assert len(texts) == 2 and all("queued" in t for t in texts)
        assert "waiting for your answer on its card" in texts[0]
        # Answered: the next message steers again.
        claude_mod._REQUEST_TO_SESSION.pop(rid)
        assert await sf._steer(cfg, override=override) is True
        assert len(pipe.sent) == 1
    finally:
        claude_mod._REQUEST_TO_SESSION.pop(rid, None)
        claude_mod._REQUEST_TO_TOOL_NAME.pop(rid, None)
        for reg in (
            claude_mod._LIVE_SESSIONS,
            claude_mod._SESSION_STDIN,
            claude_mod._SESSION_BG_STATE,
        ):
            reg.pop(sf.SID, None)


async def test_claude_other_sessions_plans_and_tool_cards_do_not_matter() -> None:
    from untether.interactive.registry import drop_session, register

    register("req-bash", session_key="s1", tool_name="Bash")
    register("req-plan", session_key="s2", tool_name="ExitPlanMode")
    try:
        assert not claude_mod.plan_approval_pending("s1")
        assert claude_mod.plan_approval_pending("s2")
    finally:
        drop_session("s1")
        drop_session("s2")


@pytest.mark.parametrize("engine", ENGINES)
async def test_an_approved_run_never_starts_in_a_fresh_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    """The conversation's process outlasts the hand-off wait, so the run would
    go to a new session, which has no plan to carry out."""
    from untether import live_sessions

    async def busy(_session_id: str, _timeout_s: float) -> str:
        return "timed_out"

    monkeypatch.setattr(
        live_sessions.live_backend(engine), "wait_for_handoff", busy, raising=False
    )
    old = _card(engine)

    async def script(runner: PlanRunner, transport: FakeTransport):
        yield _tap(old)
        await _wait_for(
            lambda: any("wasn't carried out" in t for t in _texts(transport))
        )

    runner, _ = await _drive(tmp_path, engine, script)
    assert runner.asked == []
