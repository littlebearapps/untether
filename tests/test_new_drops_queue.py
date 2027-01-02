"""#1717: ``/new`` drops follow-ups already queued on the old session.

A follow-up queued behind a running turn used to survive ``/new``: the run was
cancelled and the stored session cleared, then the queued job resumed the old
session and saved it back. Nothing sent before ``/new`` may run on, or save
back, the old session, wherever it is on its way there.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

import untether.telegram.loop as telegram_loop
from tests.telegram_fakes import FakeBot, FakeTransport, _empty_projects, _make_router
from tests.telegram_fakes import make_cfg as _make_cfg
from untether.markdown import MarkdownPresenter
from untether.model import CompletedEvent, ResumeToken, StartedEvent, UntetherEvent
from untether.runner_bridge import ExecBridgeConfig, IncomingMessage, handle_message
from untether.runners.mock import MockRunner, Return, ScriptRunner
from untether.scheduler import ThreadJob, ThreadScheduler
from untether.settings import TelegramTopicsSettings
from untether.telegram.bridge import CANCEL_CALLBACK_DATA, TelegramBridgeConfig
from untether.telegram.chat_sessions import ChatSessionStore, resolve_sessions_path
from untether.telegram.commands.topics import (
    _handle_chat_new_command,
    _handle_new_command,
)
from untether.telegram.topic_state import TopicStateStore
from untether.telegram.types import TelegramCallbackQuery, TelegramIncomingMessage
from untether.transport import MessageRef
from untether.transport_runtime import TransportRuntime

pytestmark = pytest.mark.anyio

CHAT = 123
NOTICE = "🗑️ Dropped 1 message sent just before /new"
ENGINES = ["antigravity", "claude", "codex", "opencode", "pi"]


class HeldRunner(MockRunner):
    """The first run reports its session and stays running until cancelled;
    any later run finishes at once."""

    def __init__(self, engine: str) -> None:
        super().__init__(engine=engine)
        self.calls: list[tuple[str, ResumeToken | None]] = []
        self.first_up = anyio.Event()

    async def run(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        self.calls.append((prompt.rsplit("\n", 1)[-1], resume))
        token = resume or ResumeToken(engine=self.engine, value="fresh")
        yield StartedEvent(engine=self.engine, resume=token, title="t")
        if len(self.calls) == 1:
            self.first_up.set()
            await anyio.sleep_forever()
        yield CompletedEvent(engine=self.engine, resume=token, ok=True, answer="ok")

    @property
    def prompts(self) -> list[str]:
        return [prompt for prompt, _ in self.calls]


class CardGatedTransport(FakeTransport):
    """Holds message 11's ``queued`` card in flight until ``release``."""

    def __init__(self) -> None:
        super().__init__()
        self.card_in_flight = anyio.Event()
        self.release = anyio.Event()

    async def send(self, *, channel_id: Any, message: Any, options: Any = None) -> Any:
        if (
            "queued" in message.text
            and options is not None
            and options.reply_to is not None
            and options.reply_to.message_id == 11
        ):
            self.card_in_flight.set()
            await self.release.wait()
        return await super().send(
            channel_id=channel_id, message=message, options=options
        )


def _msg(text: str, message_id: int, **kw: Any) -> TelegramIncomingMessage:
    return TelegramIncomingMessage(
        transport="telegram",
        chat_id=CHAT,
        message_id=message_id,
        text=text,
        reply_to_message_id=kw.pop("reply_to_message_id", None),
        reply_to_text=None,
        sender_id=CHAT,
        chat_type="private",
        **kw,
    )


async def _wait_for(predicate: Callable[[], Any], timeout: float = 5.0) -> None:
    with anyio.fail_after(timeout):
        while not predicate():
            await anyio.sleep(0.01)


def _texts(transport: FakeTransport) -> list[str]:
    return [c["message"].text for c in transport.send_calls + transport.edit_calls]


def _card_for(transport: FakeTransport, user_msg_id: int) -> MessageRef:
    (card,) = [
        c["ref"]
        for c in transport.send_calls
        if "queued" in c["message"].text
        and c["options"].reply_to.message_id == user_msg_id
    ]
    return card


async def _drive(
    tmp_path: Path,
    script: Callable[
        [HeldRunner, FakeTransport], AsyncIterator[TelegramIncomingMessage]
    ],
    *,
    engine: str = "codex",
    session_mode: str = "chat",
    transport: FakeTransport | None = None,
    first_up: anyio.Event | None = None,
) -> tuple[HeldRunner, FakeTransport, ResumeToken | None]:
    """Run the main loop with "A" held running on the stored conv-0."""
    state_path = tmp_path / "untether.toml"
    store = ChatSessionStore(resolve_sessions_path(state_path))
    await store.set_session_resume(CHAT, None, ResumeToken(engine, "conv-0"))
    runner = HeldRunner(engine)
    runner.first_up = first_up or runner.first_up
    transport = transport if transport is not None else FakeTransport()
    cfg = TelegramBridgeConfig(
        bot=FakeBot(),
        runtime=TransportRuntime(
            router=_make_router(runner),
            projects=_empty_projects(),
            config_path=state_path,
        ),
        chat_id=CHAT,
        startup_msg="",
        exec_cfg=ExecBridgeConfig(
            transport=transport, presenter=MarkdownPresenter(), final_notify=True
        ),
        forward_coalesce_s=0.0,
        media_group_debounce_s=0.0,
        session_mode=session_mode,
    )

    async def poller(_cfg: TelegramBridgeConfig):
        yield _msg("A", 10)
        with anyio.fail_after(5):
            await runner.first_up.wait()
        async for msg in script(runner, transport):
            yield msg
        await anyio.sleep(0.4)  # a surviving follow-up would have run by now

    await telegram_loop.run_main_loop(cfg, poller)
    stored = await ChatSessionStore(
        resolve_sessions_path(state_path)
    ).get_session_resume(CHAT, None, engine)
    return runner, transport, stored


@pytest.mark.parametrize("engine", ENGINES)
async def test_new_drops_a_queued_followup(tmp_path: Path, engine: str) -> None:
    async def script(runner: HeldRunner, transport: FakeTransport):
        yield _msg("B", 11)
        await _wait_for(lambda: any("queued" in t for t in _texts(transport)))
        await anyio.sleep(0.05)
        yield _msg("/new", 12)

    runner, transport, stored = await _drive(tmp_path, script, engine=engine)

    assert runner.prompts == ["A"]
    assert stored is None
    card = _card_for(transport, 11)
    last = [c for c in transport.edit_calls if c["ref"] == card][-1]
    assert last["message"].text.startswith(NOTICE)
    assert "reply_markup" not in last["message"].extra
    assert any("cancelled run and cleared" in t for t in _texts(transport))


async def test_messages_after_new_start_a_fresh_conversation(tmp_path: Path) -> None:
    async def script(runner: HeldRunner, transport: FakeTransport):
        yield _msg("B", 11)
        await _wait_for(lambda: any("queued" in t for t in _texts(transport)))
        yield _msg("/new", 12)
        yield _msg("C", 13)
        await _wait_for(lambda: len(runner.calls) == 2)

    runner, _, stored = await _drive(tmp_path, script)

    assert runner.calls[1:] == [("C", None)]
    assert stored == ResumeToken("codex", "fresh")


async def test_cancel_still_leaves_queued_followups_to_run(tmp_path: Path) -> None:
    async def script(runner: HeldRunner, transport: FakeTransport):
        yield _msg("B", 11)
        await _wait_for(lambda: any("queued" in t for t in _texts(transport)))
        yield _msg("/cancel", 12)
        await _wait_for(lambda: len(runner.calls) == 2)

    runner, _, stored = await _drive(tmp_path, script)

    assert runner.calls[1] == ("B", ResumeToken("codex", "conv-0"))
    assert stored == ResumeToken("codex", "conv-0")


@pytest.mark.parametrize("reply", [False, True], ids=["plain", "reply_to_run"])
@pytest.mark.parametrize("session_mode", ["chat", "stateless"])
async def test_new_drops_a_followup_whose_queued_card_is_being_sent(
    tmp_path: Path, reply: bool, session_mode: str
) -> None:
    """Not in the queue yet, so ``/new`` can't see it there."""
    if session_mode == "stateless" and not reply:
        pytest.skip("a plain stateless message is its own run")

    async def script(runner: HeldRunner, transport: FakeTransport):
        assert isinstance(transport, CardGatedTransport)
        run_card = transport.send_calls[0]["ref"].message_id
        yield _msg("B", 11, reply_to_message_id=run_card if reply else None)
        with anyio.fail_after(5):
            await transport.card_in_flight.wait()
        yield _msg("/new", 12)
        await anyio.sleep(0.1)
        transport.release.set()

    runner, transport, _ = await _drive(
        tmp_path, script, transport=CardGatedTransport(), session_mode=session_mode
    )

    assert runner.prompts == ["A"]
    card = _card_for(transport, 11)
    assert [
        c["message"].text.startswith(NOTICE)
        for c in transport.edit_calls
        if c["ref"] == card
    ] == [True]


async def test_new_stateless_drops_a_queued_reply(tmp_path: Path) -> None:
    async def script(runner: HeldRunner, transport: FakeTransport):
        run_card = transport.send_calls[0]["ref"].message_id
        yield _msg("B", 11, reply_to_message_id=run_card)
        await _wait_for(lambda: any("queued" in t for t in _texts(transport)))
        await anyio.sleep(0.05)
        yield _msg("/new", 12)

    runner, transport, _ = await _drive(tmp_path, script, session_mode="stateless")

    assert runner.prompts == ["A"]
    assert any(t.startswith(NOTICE) for t in _texts(transport))
    assert "cancelled run for this chat." in _texts(transport)


async def test_new_drops_a_job_taken_off_the_queue_but_not_running_yet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The race: the queued job has been dequeued and waits for the old
    process to exit (the #633 hand-off), so it is neither queued nor a running
    task when ``/new`` arrives."""
    waiting, release = anyio.Event(), anyio.Event()
    handoffs: list[str] = []

    async def wait_for_handoff(session_id: str, timeout_s: float) -> str:
        handoffs.append(session_id)
        if len(handoffs) == 1:
            return "free"  # A's own start
        waiting.set()
        await release.wait()
        return "exited"

    from untether import live_sessions

    monkeypatch.setattr(
        live_sessions.live_backend("claude"),
        "wait_for_handoff",
        wait_for_handoff,
        raising=False,
    )

    async def script(runner: HeldRunner, transport: FakeTransport):
        yield _msg("B", 11)
        await _wait_for(lambda: any("queued" in t for t in _texts(transport)))
        yield _msg("/cancel", 12)  # A ends; B is dequeued and waits
        with anyio.fail_after(5):
            await waiting.wait()
        yield _msg("/new", 13)
        await anyio.sleep(0.1)
        release.set()

    runner, transport, stored = await _drive(tmp_path, script, engine="claude")

    assert runner.prompts == ["A"]
    assert stored is None
    assert any(t.startswith(NOTICE) for t in _texts(transport))


@pytest.mark.parametrize("stop", ["/cancel", "/cancel to the card", "button", "/new"])
@pytest.mark.parametrize(
    ("before_run", "refused"),
    [
        ("preparing", None),
        ("preparing", "budget"),
        ("preparing", "restart"),
        ("handing over", None),
    ],
)
async def test_1955_a_stop_before_the_followups_run_begins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
    before_run: str,
    refused: str | None,
) -> None:
    """B has left the queue and its run isn't registered yet. The card keeps
    saying it was stopped when the run would have been refused anyway."""
    from untether import live_sessions

    waiting, release = anyio.Event(), anyio.Event()
    first_done = anyio.Event()

    async def wait() -> None:
        if first_done.is_set():
            waiting.set()
            await release.wait()

    if before_run == "preparing":
        original = telegram_loop._resolve_engine_run_options

        async def options(*args: Any, **kw: Any) -> Any:
            await wait()
            return await original(*args, **kw)

        monkeypatch.setattr(telegram_loop, "_resolve_engine_run_options", options)
    else:

        async def handoff(session_id: str, timeout_s: float) -> str:
            await wait()
            return "free"

        monkeypatch.setattr(
            live_sessions.live_backend("claude"),
            "wait_for_handoff",
            handoff,
            raising=False,
        )

    async def script(runner: HeldRunner, transport: FakeTransport):
        yield _msg("B", 11)
        # A has had a queued card as well.
        await _wait_for(lambda: "".join(_texts(transport)).count("queued") == 2)
        card = _card_for(transport, 11)
        first_done.set()
        yield _msg("/cancel", 12)  # A ends; B is next
        with anyio.fail_after(5):
            await waiting.wait()
        await anyio.sleep(0.1)
        sent.append(len(transport.send_calls))
        if stop == "button":
            yield TelegramCallbackQuery(
                transport="telegram",
                chat_id=CHAT,
                message_id=card.message_id,
                callback_query_id="q",
                data=CANCEL_CALLBACK_DATA,
                sender_id=CHAT,
            )
        else:
            reply_to = card.message_id if stop.endswith("card") else None
            yield _msg(stop.split()[0], 13, reply_to_message_id=reply_to)
        await anyio.sleep(0.1)
        if refused == "budget":
            monkeypatch.setattr("untether.budget_gate.daily_gate", lambda _: (9.0, 5.0))
        elif refused == "restart":
            monkeypatch.setattr("untether.shutdown.is_shutting_down", lambda: True)
        release.set()

    sent: list[int] = []
    runner, transport, _ = await _drive(tmp_path, script, engine="claude")

    assert runner.prompts == ["A"]
    card = _card_for(transport, 11)
    last = [c for c in transport.edit_calls if c["ref"] == card][-1]
    assert ("cancelled" if stop != "/new" else NOTICE) in last["message"].text
    assert card not in transport.delete_calls
    replies = [c["message"].text for c in transport.send_calls[sent[0] :]]
    assert not any("nothing" in t or "udget" in t for t in replies)


@pytest.mark.parametrize("stop", ["/cancel", "button"])
async def test_1955_a_stop_right_behind_the_card_of_an_idle_chats_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    """As seen live: no run before it. A resumed session's message gets a queued
    card too, and is stopped while its run is still being prepared."""
    preparing, release = anyio.Event(), anyio.Event()
    original = telegram_loop._resolve_engine_run_options

    async def options(*args: Any, **kw: Any) -> Any:
        preparing.set()
        await release.wait()
        return await original(*args, **kw)

    monkeypatch.setattr(telegram_loop, "_resolve_engine_run_options", options)

    async def script(runner: HeldRunner, transport: FakeTransport):
        if stop == "button":
            yield TelegramCallbackQuery(
                transport="telegram",
                chat_id=CHAT,
                message_id=_card_for(transport, 10).message_id,
                callback_query_id="q",
                data=CANCEL_CALLBACK_DATA,
                sender_id=CHAT,
            )
        else:
            yield _msg("/cancel", 11)
        await anyio.sleep(0.1)
        release.set()
        await anyio.sleep(0.3)
        if runner.prompts:
            yield _msg("/cancel", 12)  # missed: end it, so the test can fail

    runner, transport, _ = await _drive(tmp_path, script, first_up=preparing)
    assert runner.prompts == []
    card = _card_for(transport, 10)
    last = [c for c in transport.edit_calls if c["ref"] == card][-1]
    assert "cancelled" in last["message"].text
    assert not any("nothing" in t for t in _texts(transport))


@pytest.mark.parametrize("dropped", [True, False])
async def test_1955_a_stopped_message_gets_no_engine_unavailable_error(
    dropped: bool,
) -> None:
    from untether.telegram import arrival_order
    from untether.telegram.commands.executor import _send_runner_unavailable

    transport = FakeTransport()
    token = arrival_order.SETTLED.set(lambda: dropped)
    try:
        await _send_runner_unavailable(
            ExecBridgeConfig(
                transport=transport, presenter=MarkdownPresenter(), final_notify=True
            ),
            chat_id=CHAT,
            user_msg_id=11,
            resume_token=None,
            runner=HeldRunner("codex"),
            reason="not installed",
        )
    finally:
        arrival_order.SETTLED.reset(token)
    assert len(transport.send_calls) == (0 if dropped else 1)


async def test_a_run_from_before_new_never_saves_its_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run reporting its session just as ``/new`` clears it, on an engine
    whose cancel first winds the live session down (Claude, Codex app-server,
    Antigravity): the save must not land after the clear."""
    from untether import live_sessions

    async def slow_close(session_id: str, reason: str) -> bool:
        await anyio.sleep(0.3)
        return False

    monkeypatch.setattr(
        live_sessions.live_backend("claude"),
        "close_steer_window",
        slow_close,
        raising=False,
    )
    reporting, release = anyio.Event(), anyio.Event()
    original = ThreadScheduler.note_thread_known

    async def slow(self: ThreadScheduler, token: ResumeToken, done: anyio.Event):
        await original(self, token, done)
        reporting.set()
        await release.wait()

    monkeypatch.setattr(ThreadScheduler, "note_thread_known", slow)

    async def script(runner: HeldRunner, transport: FakeTransport):
        yield _msg("/new", 12)
        await _wait_for(lambda: any("cleared" in t for t in _texts(transport)))
        release.set()

    _, _, stored = await _drive(tmp_path, script, engine="claude", first_up=reporting)
    assert stored is None


async def test_handle_message_does_not_start_once_superseded() -> None:
    """The gate every start and recovery re-entry (auto-continue, resend,
    stream-idle retry) passes right before it registers as a running task."""
    runner = ScriptRunner([Return(answer="no")], engine="claude")
    running: dict = {}
    transport = FakeTransport()

    async def may_start() -> bool:
        return False

    await handle_message(
        ExecBridgeConfig(
            transport=transport, presenter=MarkdownPresenter(), final_notify=True
        ),
        runner=runner,
        incoming=IncomingMessage(channel_id=CHAT, message_id=1, text="continue"),
        resume_token=ResumeToken("claude", "s"),
        running_tasks=running,
        may_start=may_start,
    )
    assert runner.calls == []
    assert running == {}
    assert transport.send_calls == []


# --- the scheduler's own part ---


def _job(
    user_msg_id: int,
    *,
    session: str = "s1",
    thread_id: int | None = None,
    chat_id: int = CHAT,
    card: int | None = None,
) -> ThreadJob:
    return ThreadJob(
        chat_id=chat_id,
        user_msg_id=user_msg_id,
        text=str(user_msg_id),
        resume_token=ResumeToken("codex", session),
        thread_id=thread_id,
        progress_ref=None if card is None else MessageRef(chat_id, card),
    )


async def _with_scheduler(
    body: Callable[[ThreadScheduler, list[int]], Awaitable[None]],
    *,
    inject: Any = None,
) -> list[int]:
    """Every session is busy with a previous run until ``body`` returns."""
    ran: list[int] = []

    async def run_job(job: ThreadJob) -> None:
        ran.append(int(job.user_msg_id))

    async with anyio.create_task_group() as tg:
        scheduler = ThreadScheduler(task_group=tg, run_job=run_job, inject_job=inject)
        busy = anyio.Event()
        for session in ("s1", "s2"):
            await scheduler.note_thread_known(ResumeToken("codex", session), busy)
        await body(scheduler, ran)
        busy.set()
    assert scheduler._unstarted == {}
    assert scheduler._queued_by_progress == {}
    return ran


async def test_drop_for_new_keeps_other_topics_and_chats() -> None:
    async def body(scheduler: ThreadScheduler, _ran: list[int]) -> None:
        # Two held at the head of their session's queue, the rest behind.
        await scheduler.enqueue(_job(1, thread_id=6, card=101))
        await scheduler.enqueue(_job(2, thread_id=10, session="s2", card=102))
        await anyio.sleep(0.05)
        await scheduler.enqueue(_job(3, thread_id=10, card=103))
        await scheduler.enqueue(_job(4, thread_id=10))  # no queued card
        await scheduler.enqueue(_job(5, chat_id=CHAT + 1, thread_id=10, card=105))
        dropped = scheduler.drop_for_new(
            CHAT, thread_filter=lambda thread_id: thread_id == 10, thread_id=10
        )
        assert sorted(j.user_msg_id for j in dropped) == [2, 3, 4]

    assert sorted(await _with_scheduler(body)) == [1, 5]


async def test_drop_for_new_reaches_a_job_offered_to_a_live_session() -> None:
    """Claude, Codex app-server, Antigravity live sessions (#935)."""
    offered = anyio.Event()

    async def inject(job: ThreadJob, *, cancel: Any) -> bool:
        offered.set()
        while not cancel.cancelled:
            await anyio.sleep(0.01)
        return False

    async def body(scheduler: ThreadScheduler, _ran: list[int]) -> None:
        await scheduler.enqueue(_job(1, card=101))
        with anyio.fail_after(2):
            await offered.wait()
        assert [j.user_msg_id for j in scheduler.drop_for_new(CHAT)] == [1]

    assert await _with_scheduler(body, inject=inject) == []


async def test_a_superseded_job_is_never_offered_to_a_live_session() -> None:
    offers: list[int] = []

    async def inject(job: ThreadJob, *, cancel: Any) -> bool:
        offers.append(int(job.user_msg_id))
        return True

    async def body(scheduler: ThreadScheduler, _ran: list[int]) -> None:
        guard = scheduler.reset_guard(CHAT, None)
        assert not guard()
        scheduler.drop_for_new(CHAT)
        assert guard()
        assert not scheduler.reset_guard(CHAT, None)()
        assert not scheduler.reset_guard(CHAT + 1, None)()
        await scheduler.enqueue(replace(_job(1), superseded=guard))

    # It reaches run_job, which is where the loop drops it with a notice.
    assert await _with_scheduler(body, inject=inject) == [1]
    assert offers == []


# --- the two stored-session handlers ---


@pytest.mark.parametrize("path", ["topic", "chat"])
async def test_new_handlers_close_only_their_topics_cards(
    tmp_path: Path, path: str
) -> None:
    transport = FakeTransport()
    msg = replace(
        _msg("/new", 50, thread_id=10, is_topic_message=True, is_forum=True),
        chat_type="supergroup",
    )

    async def body(scheduler: ThreadScheduler, _ran: list[int]) -> None:
        await scheduler.enqueue(_job(1, thread_id=6, card=101))
        await scheduler.enqueue(_job(2, thread_id=10, card=102))
        await scheduler.enqueue(_job(3, thread_id=10))
        if path == "topic":
            await _handle_new_command(
                replace(
                    _make_cfg(transport),
                    topics=TelegramTopicsSettings(enabled=True, scope="all"),
                ),
                msg,
                store=TopicStateStore(tmp_path / "topics.json"),
                resolved_scope="all",
                scope_chat_ids=frozenset({CHAT}),
                running_tasks={},
                scheduler=scheduler,
            )
        else:
            await _handle_chat_new_command(
                _make_cfg(transport),
                msg,
                ChatSessionStore(tmp_path / "sessions.json"),
                (CHAT, 1),
                running_tasks={},
                scheduler=scheduler,
            )

    assert await _with_scheduler(body) == [1]
    (edit,) = transport.edit_calls
    assert edit["ref"].message_id == 102
    assert edit["message"].text.startswith(NOTICE)
    # The one without a card gets a reply; then /new's own.
    notice, reply = transport.send_calls
    assert notice["message"].text.startswith(NOTICE)
    assert notice["options"].reply_to.message_id == 3
    assert "cancelled run and cleared stored sessions" in reply["message"].text


async def test_loop_fire_cancelled_during_its_notice_does_not_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from untether import loop_scheduler

    entry = SimpleNamespace(
        cancelled=False,
        iteration_count=0,
        max_iterations=5,
        chat_id=CHAT,
        thread_id=None,
        token="t",
    )

    class Transport(FakeTransport):
        async def send(self, **kwargs: Any) -> Any:
            entry.cancelled = True  # /new while the notice is being sent
            return await super().send(**kwargs)

    async def run_job(*_args: Any) -> None:
        raise AssertionError("ran on the old session")

    monkeypatch.setattr(loop_scheduler, "_RUN_JOB", run_job)
    monkeypatch.setattr(loop_scheduler, "_TRANSPORT", Transport())
    assert await loop_scheduler._spawn_loop_iteration(entry) is False  # type: ignore[arg-type]
