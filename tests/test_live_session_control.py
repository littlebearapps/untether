"""#776 phase 07: control paths (cancel, drain, busy) with live sessions."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import anyio
import pytest

from tests.telegram_fakes import FakeTransport
from tests.test_live_session_harness import _drive, _watchdog
from untether import runner_bridge as rb
from untether.model import ResumeToken
from untether.runner_bridge import (
    RunningTask,
    close_idle_live_sessions,
    running_task_is_live_idle,
    unique_running_tasks,
)
from untether.runners import claude as claude_mod
from untether.runners.claude import ClaudeStreamState, LiveSession
from untether.transport import MessageRef

pytestmark = pytest.mark.anyio


def _task(*, live: bool, idle: bool, sid: str = "s-ctl") -> RunningTask:
    state = ClaudeStreamState()
    state.live_mode = live
    state.completed_turns = 1
    state.turn_open = not idle
    task = RunningTask(
        edits=SimpleNamespace(stream=SimpleNamespace(engine_state=state))  # type: ignore[arg-type]
    )
    task.resume = ResumeToken(engine="claude", value=sid)
    return task


def test_unique_running_tasks_dedupes_turn_aliases() -> None:
    task = _task(live=True, idle=False)
    other = _task(live=False, idle=False, sid="s2")
    running = {
        MessageRef(channel_id=1, message_id=1): task,
        MessageRef(channel_id=1, message_id=7): task,  # a turn's alias
        MessageRef(channel_id=1, message_id=9): other,
    }
    assert [t for _, t in unique_running_tasks(running)] == [task, other]


@pytest.mark.parametrize(
    ("live", "idle", "expected"),
    [(True, True, True), (True, False, False), (False, True, False)],
)
def test_running_task_is_live_idle(live: bool, idle: bool, expected: bool) -> None:
    assert running_task_is_live_idle(_task(live=live, idle=idle)) is expected


async def test_close_idle_live_sessions_closes_only_idle() -> None:
    class _Pipe:
        closed = False

        async def aclose(self) -> None:
            self.closed = True

    idle_pipe, busy_pipe = _Pipe(), _Pipe()
    idle_task = _task(live=True, idle=True, sid="s-idle")
    busy_task = _task(live=True, idle=False, sid="s-busy")
    for sid, task, pipe in (
        ("s-idle", idle_task, idle_pipe),
        ("s-busy", busy_task, busy_pipe),
    ):
        claude_mod._LIVE_SESSIONS[sid] = LiveSession(
            session_id=sid, state=task.edits.stream.engine_state, stdin=pipe
        )
    try:
        running = {
            MessageRef(channel_id=1, message_id=1): idle_task,
            MessageRef(channel_id=1, message_id=2): busy_task,
        }
        assert await close_idle_live_sessions(running, "drain") == 1
        assert idle_pipe.closed and not busy_pipe.closed
        assert idle_task.edits.stream.engine_state.live_close_reason == "drain"
    finally:
        claude_mod._LIVE_SESSIONS.pop("s-idle", None)
        claude_mod._LIVE_SESSIONS.pop("s-busy", None)


async def test_cancel_idle_live_session_closes_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/cancel while the session holds for a background task: stdin closes,
    the CLI stops the task and exits cleanly — no SIGTERM, no quarantine —
    and the user is told which task was stopped."""
    from untether.session_quarantine import get_quarantine_store

    _watchdog(monkeypatch)
    running_tasks: dict[MessageRef, RunningTask] = {}
    streams: list[Any] = []

    async def cancel_when_idle() -> None:
        with anyio.fail_after(20):
            while True:
                tasks = [t for _, t in unique_running_tasks(running_tasks)]
                live = claude_mod.get_live_session("fake-live-session")
                # A human /cancel arrives after the bridge has delivered turn 1
                # and subscribed to lifecycle notices.
                if (
                    tasks
                    and running_task_is_live_idle(tasks[0])
                    and live is not None
                    and live.listeners
                ):
                    streams.append(tasks[0].edits.stream)
                    tasks[0].cancel_requested.set()
                    return
                await anyio.sleep(0.02)

    holder: dict[str, Any] = {}

    async def drive() -> None:
        holder["t"] = await _drive(
            "bg_bash_wake", wake_s=30, running_tasks=running_tasks
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(cancel_when_idle)
        tg.start_soon(drive)

    stream = streams[0]
    assert stream.engine_state.live_close_reason == "cancel"
    assert stream.sigterm_sent is False
    # -2: the SIGINT came while the fake was already on its way out after EOF.
    assert stream.proc_returncode in (0, -2)
    assert not get_quarantine_store().is_quarantined("claude", "fake-live-session")
    texts = [c["message"].text for c in holder["t"].send_calls]
    # #1877: "Stopped" only once it's true.
    said = [t for t in texts if t.startswith("⏹")]
    assert said == [
        "⏹ Stopping 1 background task: bg b1.",
        "⏹ Stopped. ↩️ Reply to continue in the same session.",
    ]
    assert running_tasks == {}


async def test_handle_cancel_fallback_counts_a_live_run_once() -> None:
    from tests.test_telegram_bridge import make_cfg
    from untether.telegram.commands.cancel import handle_cancel
    from untether.telegram.types import TelegramIncomingMessage

    transport = FakeTransport()
    task = _task(live=True, idle=False)
    running = {
        MessageRef(channel_id=123, message_id=1): task,
        MessageRef(channel_id=123, message_id=5): task,  # follow-up turn alias
    }
    msg = TelegramIncomingMessage(
        transport="telegram",
        chat_id=123,
        message_id=10,
        text="/cancel",
        reply_to_message_id=None,
        reply_to_text=None,
        sender_id=123,
    )
    await handle_cancel(make_cfg(transport), msg, running)
    assert task.cancel_requested.is_set()
    assert transport.send_calls == []

    # #1877: a second one right after it gets an answer, also as a reply.
    await handle_cancel(make_cfg(transport), msg, running)
    msg = replace(msg, reply_to_message_id=5, message_id=11)
    await handle_cancel(make_cfg(transport), msg, running)
    texts = [c["message"].text for c in transport.send_calls]
    assert texts == ["already stopping it."] * 2


def test_rb_exports() -> None:
    assert callable(rb.close_idle_live_sessions)


@pytest.mark.parametrize("ended", [False, True], ids=["busy", "its work ended"])
@pytest.mark.parametrize("other", ["working", "idle", None])
async def test_1888_cancel_is_for_the_run_that_still_works(
    other: str | None, ended: bool
) -> None:
    """The run that /new stopped was still sending its messages: "multiple runs
    active", and the new one carried on."""
    from tests.test_telegram_bridge import make_cfg
    from untether.telegram.commands.cancel import handle_cancel
    from untether.telegram.types import TelegramIncomingMessage

    transport = FakeTransport()
    stopping = _task(live=True, idle=ended)
    stopping.cancel_requested.set()
    running = {MessageRef(channel_id=123, message_id=1): stopping}
    if other is not None:
        new = _task(live=True, idle=other == "idle")
        running[MessageRef(channel_id=123, message_id=5)] = new
    msg = TelegramIncomingMessage(
        transport="telegram",
        chat_id=123,
        message_id=10,
        text="/cancel",
        reply_to_message_id=None,
        reply_to_text=None,
        sender_id=123,
    )
    await handle_cancel(make_cfg(transport), msg, running)
    texts = [c["message"].text for c in transport.send_calls]
    assert texts == ([] if other == "working" else ["already stopping it."])
    if other is not None:
        assert new.cancel_requested.is_set() is (other == "working")


@pytest.mark.parametrize("how", ["typed", "reply", "button"])
async def test_1935_second_cancel_leaves_another_idle_session_alone(
    monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Antigravity's run is gone within 0.1 s, so the second /cancel found only
    another project's idle session and closed that."""
    from tests.test_telegram_bridge import make_cfg
    from untether.telegram.commands import cancel
    from untether.telegram.types import TelegramCallbackQuery, TelegramIncomingMessage

    transport = FakeTransport()
    working, idle = _task(live=True, idle=False), _task(live=True, idle=True)
    elsewhere = _task(live=True, idle=True)
    card = MessageRef(channel_id=123, message_id=1)
    running = {
        card: working,
        MessageRef(channel_id=123, message_id=5): idle,
        MessageRef(channel_id=9, message_id=5): elsewhere,
    }
    msg = TelegramIncomingMessage(
        transport="telegram",
        chat_id=123,
        message_id=10,
        text="/cancel",
        reply_to_message_id=None,
        reply_to_text=None,
        sender_id=123,
    )
    if how == "button":
        query = TelegramCallbackQuery(
            transport="telegram",
            chat_id=123,
            message_id=1,
            callback_query_id="q",
            data="untether:cancel",
            sender_id=123,
        )
        await cancel.handle_callback_cancel(make_cfg(transport), query, running)
    else:
        first = replace(msg, reply_to_message_id=1) if how == "reply" else msg
        await cancel.handle_cancel(make_cfg(transport), first, running)
    assert working.cancel_requested.is_set()
    del running[card]  # gone already

    await cancel.handle_cancel(make_cfg(transport), msg, running)
    assert not idle.cancel_requested.is_set()
    texts = [c["message"].text for c in transport.send_calls]
    assert texts == ["already stopping it."]

    # A message still queued is cancelled as before.
    scheduler = SimpleNamespace(
        queued_for_chat=lambda *_a, **_k: [
            SimpleNamespace(progress_ref=card, listed_as=card, context=None)
        ],
        cancel_queued=AsyncMock(return_value=object()),
        drop_unwritten_answers=lambda *_a, **_k: None,
    )
    monkeypatch.setattr(cancel, "_edit_cancelled_message", AsyncMock())
    await cancel.handle_cancel(make_cfg(transport), msg, running, scheduler)  # type: ignore[arg-type]
    assert scheduler.cancel_queued.await_count == 1
    assert len(transport.send_calls) == 1 and not idle.cancel_requested.is_set()

    await cancel.handle_cancel(make_cfg(transport), replace(msg, chat_id=9), running)
    assert elsewhere.cancel_requested.is_set()  # another chat's own /cancel

    monkeypatch.setattr(cancel, "_SECOND_CANCEL_S", 0.0)  # later
    await cancel.handle_cancel(make_cfg(transport), msg, running)
    assert idle.cancel_requested.is_set()  # meant for it by now


async def test_1887_cancel_beside_a_stopping_run_drops_the_waiting_message() -> None:
    """ "already stopping it." was the whole answer, and the /continue that waited
    for a settings command ran after all."""
    from tests.test_telegram_bridge import make_cfg
    from untether.telegram import arrival_order
    from untether.telegram.commands.cancel import handle_cancel
    from untether.telegram.types import TelegramIncomingMessage

    transport = FakeTransport()
    stopping = _task(live=True, idle=False)
    stopping.cancel_requested.set()
    msg = TelegramIncomingMessage(
        transport="telegram",
        chat_id=123,
        message_id=10,
        text="/cancel",
        reply_to_message_id=None,
        reply_to_text=None,
        sender_id=123,
    )
    ticket = arrival_order.take((123, None, None))
    try:
        await arrival_order.wait_turn(ticket)
        running = {MessageRef(channel_id=123, message_id=1): stopping}
        await handle_cancel(make_cfg(transport), msg, running)
    finally:
        arrival_order.done(ticket)
    assert ticket.dropped_by == "cancel"  # it says so itself
    assert transport.send_calls == []


@pytest.mark.parametrize("how", ["named", "ended just now", "answer on its way"])
@pytest.mark.parametrize("command", ["/cancel", "/new"])
async def test_1877_a_typed_cancel_is_always_answered(
    monkeypatch: pytest.MonkeyPatch, how: str, command: str
) -> None:
    """The work ended as /cancel came, or the answer wasn't out yet: everything
    stopped, and the chat was told nothing."""
    from tests.test_live_session_harness import _OrderedTransport
    from tests.test_telegram_bridge import make_cfg
    from untether.telegram.commands.cancel import handle_cancel
    from untether.telegram.types import TelegramIncomingMessage

    _watchdog(monkeypatch)
    replies = FakeTransport()
    running: dict[MessageRef, RunningTask] = {}
    out = anyio.Event()
    edit = _OrderedTransport.edit

    async def slow(self: Any, **kwargs: Any) -> Any:
        if how == "answer on its way" and "waiting" in kwargs["message"].text:
            await out.wait()
        return await edit(self, **kwargs)

    monkeypatch.setattr(_OrderedTransport, "edit", slow)
    if how == "ended just now":
        monkeypatch.setattr(claude_mod, "live_task_descriptions", lambda _state: [])
    msg = TelegramIncomingMessage(
        transport="telegram",
        chat_id=123,
        message_id=12,
        text=command,
        reply_to_message_id=None,
        reply_to_text=None,
        sender_id=123,
    )

    async def stop() -> None:
        while True:
            await anyio.sleep(0.02)
            tasks = [t for _, t in unique_running_tasks(running)]
            live = claude_mod.get_live_session("fake-live-session")
            if (
                tasks
                and running_task_is_live_idle(tasks[0])
                and live is not None
                and live.state.tasks
                and (
                    live.listeners
                    and (how == "answer on its way" or tasks[0].final_sent)
                )
            ):
                break
        await anyio.sleep(0.1)
        if command == "/new":
            tasks[0].reset.set()
            tasks[0].cancel_requested.set()
        else:
            await handle_cancel(make_cfg(replies), msg, running)
        await anyio.sleep(0.3)
        out.set()

    holder: dict[str, Any] = {}

    async def drive() -> None:
        holder["t"] = await _drive("bg_bash_wake", wake_s=30, running_tasks=running)

    with anyio.fail_after(20):
        async with anyio.create_task_group() as tg:
            tg.start_soon(stop)
            tg.start_soon(drive)

    assert replies.send_calls == []
    said = [t for _, t, _ in holder["t"].log if t.startswith("\u23f9 S")]
    stopping = "\u23f9 Stopping 1 background task: bg b1."
    stopped = "\u23f9 Stopped."
    if command == "/cancel":  # after /new a reply starts a new session (#1894)
        stopped += " ↩️ Reply to continue in the same session."
    if how == "named" or (how != "ended just now" and command == "/cancel"):
        assert said == [stopping, stopped]
    else:  # /new has a reply of its own
        assert said == ([stopped] if command == "/cancel" else [])
    assert any("waiting" in t for _, t, _ in holder["t"].log)  # the answer is out
