from __future__ import annotations

from collections.abc import Callable
from typing import Any

import anyio
import pytest

from tests.test_telegram_queue import FakeBot
from untether.telegram.api_models import Chat, Message
from untether.telegram.bridge import TelegramTransport
from untether.telegram.client import TelegramClient, TelegramRetryAfter
from untether.telegram.client_api import SendOutcome
from untether.telegram.outbox import OutboxOp, TelegramOutbox
from untether.transport import RenderedMessage, message_kind

pytestmark = pytest.mark.anyio


class ControlledBot(FakeBot):
    def __init__(self) -> None:
        super().__init__()
        self.texts: list[str] = []
        self.blocker_started = anyio.Event()
        self.release_blocker = anyio.Event()
        self.working_started = anyio.Event()
        self.release_working = anyio.Event()
        self.deleted = anyio.Event()

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_to_message_id: int | None = None,
        disable_notification: bool | None = False,
        message_thread_id: int | None = None,
        entities: list[dict[str, Any]] | None = None,
        parse_mode: str | None = None,
        reply_markup: dict | None = None,
        *,
        replace_message_id: int | None = None,
        on_failure: Callable[[SendOutcome], None] | None = None,
    ) -> Message | None:
        self.texts.append(text)
        if text == "blocker":
            self.blocker_started.set()
            await self.release_blocker.wait()
        if text == "working":
            self.working_started.set()
            await self.release_working.wait()
        return await super().send_message(
            chat_id=chat_id,
            text=text,
            reply_to_message_id=reply_to_message_id,
            disable_notification=disable_notification,
            message_thread_id=message_thread_id,
            entities=entities,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
            replace_message_id=replace_message_id,
            on_failure=on_failure,
        )

    async def delete_message(self, chat_id: int, message_id: int) -> bool:
        result = await super().delete_message(chat_id, message_id)
        self.deleted.set()
        return result


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("followup_progress", ["blocker", "barrier"]),
        ("progress", ["blocker", "working", "barrier"]),
    ],
)
async def test_cancelled_queued_progress(kind: str, expected: list[str]) -> None:
    bot = ControlledBot()
    client = TelegramClient(client=bot, private_chat_rps=0.0)
    progress_scope = anyio.CancelScope()
    progress_stopped = anyio.Event()

    async def send_progress() -> None:
        with progress_scope, message_kind(kind):
            await client.send_message(chat_id=1, text="working")
        progress_stopped.set()

    with anyio.fail_after(5):
        await client._outbox.ensure_worker()
        try:
            await client.send_message(1, "blocker", wait=False)
            await bot.blocker_started.wait()
            async with anyio.create_task_group() as tg:
                tg.start_soon(send_progress)
                while not any(
                    op.kind == kind for op in client._outbox._pending.values()
                ):
                    await anyio.lowlevel.checkpoint()
                progress_scope.cancel()
                await progress_stopped.wait()
                bot.release_blocker.set()
                bot.release_working.set()
                await client.send_message(1, "barrier")
        finally:
            bot.release_blocker.set()
            bot.release_working.set()
            await client.close()

    assert bot.texts == expected


async def test_async_question_timeout_withdraws_the_queued_preview(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_exec_bridge import FakeTransport, _KeyboardPresenter, _make_edits
    from untether import runner_bridge as bridge

    bot = ControlledBot()
    client = TelegramClient(client=bot, private_chat_rps=0.0)
    edits = _make_edits(FakeTransport(), _KeyboardPresenter())
    queue_bot = FakeBot()
    monkeypatch.setattr(queue_bot, "send_message", client.send_message)
    edits.transport = TelegramTransport(queue_bot)
    monkeypatch.setattr(bridge, "_NOTIFY_LANDING_TIMEOUT_S", 0.05)
    with anyio.fail_after(5):
        await client._outbox.ensure_worker()
        try:
            await client.send_message(123, "blocker", wait=False)
            await bot.blocker_started.wait()
            await edits._push_async_question("Which language?")
            bot.release_blocker.set()
            await client.send_message(123, "barrier")
        finally:
            bot.release_blocker.set()
            await client.close()

    assert bot.texts == ["blocker", "barrier"]


@pytest.mark.parametrize("kind", ["followup_progress", "async_question"])
async def test_cancelled_dispatched_progress_is_deleted_after_late_send(
    kind: str,
) -> None:
    bot = ControlledBot()
    client = TelegramClient(client=bot, private_chat_rps=0.0)
    progress_scope = anyio.CancelScope()
    progress_stopped = anyio.Event()

    async def send_progress() -> None:
        with progress_scope, message_kind(kind):
            await client.send_message(chat_id=1, text="working")
        progress_stopped.set()

    with anyio.fail_after(5):
        await client._outbox.ensure_worker()
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(send_progress)
                await bot.working_started.wait()
                progress_scope.cancel()
                await progress_stopped.wait()
                bot.release_working.set()
                with anyio.move_on_after(1):
                    await bot.deleted.wait()
                was_deleted = bot.deleted.is_set()
        finally:
            bot.release_working.set()
            await client.close()

    assert was_deleted
    assert bot.delete_calls == [(1, 1)]


async def test_late_unconfirmed_progress_keeps_the_unconfirmed_claim() -> None:
    started = anyio.Event()
    release = anyio.Event()
    stopped = anyio.Event()
    scope = anyio.CancelScope()

    class UnknownSendBot(FakeBot):
        def __init__(self) -> None:
            super().__init__()
            self.unknown = False

        async def send_message(
            self,
            chat_id: int,
            text: str,
            reply_to_message_id: int | None = None,
            disable_notification: bool | None = False,
            message_thread_id: int | None = None,
            entities: list[dict[str, Any]] | None = None,
            parse_mode: str | None = None,
            reply_markup: dict | None = None,
            *,
            replace_message_id: int | None = None,
            on_failure: Callable[[SendOutcome], None] | None = None,
        ) -> Message | None:
            if text == "working":
                started.set()
                await release.wait()
                self.unknown = True
                return None
            return Message(message_id=2, chat=Chat(id=chat_id, type="private"))

        def pop_unconfirmed_send(self, _chat_id: int) -> bool:
            result = self.unknown
            self.unknown = False
            return result

    bot = UnknownSendBot()

    client = TelegramClient(client=bot, private_chat_rps=0.0)

    class QueueBot(FakeBot):
        async def send_message(
            self,
            chat_id: int,
            text: str,
            reply_to_message_id: int | None = None,
            disable_notification: bool | None = False,
            message_thread_id: int | None = None,
            entities: list[dict[str, Any]] | None = None,
            parse_mode: str | None = None,
            reply_markup: dict | None = None,
            *,
            replace_message_id: int | None = None,
            on_failure: Callable[[SendOutcome], None] | None = None,
        ) -> Message | None:
            return await client.send_message(
                chat_id,
                text,
                reply_to_message_id,
                disable_notification,
                message_thread_id,
                entities,
                parse_mode,
                reply_markup,
                replace_message_id=replace_message_id,
                on_failure=on_failure,
            )

        def pop_unconfirmed_send(self, chat_id: int) -> bool:
            return client.pop_unconfirmed_send(chat_id)

    queue_bot = QueueBot()
    transport = TelegramTransport(queue_bot)

    async def send_progress() -> None:
        message = RenderedMessage(
            text="working",
            extra={
                "reply_markup": {
                    "inline_keyboard": [
                        [{"text": "cancel", "callback_data": "untether:cancel"}]
                    ]
                }
            },
        )
        with scope, message_kind("followup_progress"):
            await transport.send(channel_id=1, message=message)
        stopped.set()

    with anyio.fail_after(5):
        await client._outbox.ensure_worker()
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(send_progress)
                await started.wait()
                scope.cancel()
                await stopped.wait()
                release.set()
                await client.send_message(1, "barrier")
        finally:
            release.set()
            await client.close()

    assert transport.claim_unconfirmed_progress(1, int(transport._wall_clock()))


async def test_abandoned_retry_after_is_not_requeued() -> None:
    started = anyio.Event()
    release = anyio.Event()
    stopped = anyio.Event()
    scope = anyio.CancelScope()

    class RetryBot(ControlledBot):
        async def send_message(
            self,
            chat_id: int,
            text: str,
            reply_to_message_id: int | None = None,
            disable_notification: bool | None = False,
            message_thread_id: int | None = None,
            entities: list[dict[str, Any]] | None = None,
            parse_mode: str | None = None,
            reply_markup: dict | None = None,
            *,
            replace_message_id: int | None = None,
            on_failure: Callable[[SendOutcome], None] | None = None,
        ) -> Message | None:
            if text == "working":
                self.texts.append(text)
                started.set()
                await release.wait()
                raise TelegramRetryAfter(0)
            return await super().send_message(
                chat_id,
                text,
                reply_to_message_id,
                disable_notification,
                message_thread_id,
                entities,
                parse_mode,
                reply_markup,
                replace_message_id=replace_message_id,
                on_failure=on_failure,
            )

    bot = RetryBot()
    client = TelegramClient(client=bot, private_chat_rps=0.0)

    async def send_progress() -> None:
        with scope, message_kind("followup_progress"):
            await client.send_message(1, "working")
        stopped.set()

    with anyio.fail_after(5):
        await client._outbox.ensure_worker()
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(send_progress)
                await started.wait()
                scope.cancel()
                await stopped.wait()
                release.set()
                await client.send_message(1, "barrier")
        finally:
            release.set()
            await client.close()

    assert bot.texts == ["working", "barrier"]
    assert bot.delete_calls == []


async def test_cancel_after_send_completed_still_discards_result() -> None:
    started = anyio.Event()
    release = anyio.Event()
    callback_started = anyio.Event()
    release_callback = anyio.Event()
    stopped = anyio.Event()
    scope = anyio.CancelScope()

    async def execute() -> object:
        started.set()
        await release.wait()
        return "message-ref"

    async def cleanup(_result: object) -> None:
        callback_started.set()
        await release_callback.wait()

    client = TelegramClient(client=ControlledBot(), private_chat_rps=0.0)

    async def wait_for_send() -> None:
        with scope:
            await client.enqueue_op(
                key=("test", 1),
                label="test",
                execute=execute,
                priority=0,
                chat_id=1,
                on_abandoned=cleanup,
            )
        stopped.set()

    with anyio.fail_after(5):
        await client._outbox.ensure_worker()
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(wait_for_send)
                await started.wait()
                async with client._outbox._cond:
                    scope.cancel()
                    release.set()
                    await anyio.lowlevel.checkpoint()
                await callback_started.wait()
                release_callback.set()
                await stopped.wait()
        finally:
            release.set()
            release_callback.set()
            await client.close()

    assert stopped.is_set()


@pytest.mark.parametrize("late", ["edit", "replacement"])
async def test_late_progress_never_drops_the_final_queued_on_its_placeholder(
    late: str,
) -> None:
    """The turn keeps its "queued" placeholder when its progress send is
    given up, and its final is edited into it. Deleting the placeholder when
    the late progress lands would drop that queued edit: a lost answer."""
    started = anyio.Event()
    release = anyio.Event()
    stopped = anyio.Event()
    scope = anyio.CancelScope()

    class SlowBot(FakeBot):
        def __init__(self) -> None:
            super().__init__()
            self.visible = {99: "queued"}

        async def _stall(self, text: str) -> None:
            if text == "working":
                started.set()
                await release.wait()

        async def send_message(  # type: ignore[override]
            self, chat_id: int, text: str, *args: Any, **kwargs: Any
        ) -> Message | None:
            await self._stall(text)
            self.visible[100] = text
            return Message(message_id=100, chat=Chat(id=chat_id, type="private"))

        async def edit_message_text(  # type: ignore[override]
            self, chat_id: int, message_id: int, text: str, *args: Any, **kwargs: Any
        ) -> Message | None:
            await self._stall(text)
            self.visible[message_id] = text
            return Message(message_id=message_id, chat=Chat(id=chat_id, type="private"))

        async def delete_message(self, chat_id: int, message_id: int) -> bool:
            return self.visible.pop(message_id, None) is not None

    bot = SlowBot()
    client = TelegramClient(client=bot, private_chat_rps=0.0)

    async def progress() -> None:
        with scope, message_kind("followup_progress"):
            if late == "edit":
                await client.edit_message_text(1, 99, "working")
            else:
                await client.send_message(1, "working", replace_message_id=99)
        stopped.set()

    async def final() -> None:
        with message_kind("final"):
            await client.edit_message_text(1, 99, "ANSWER")

    with anyio.fail_after(5):
        await client._outbox.ensure_worker()
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(progress)
                await started.wait()
                scope.cancel()
                await stopped.wait()
                tg.start_soon(final)
                while not client._outbox._pending:
                    await anyio.lowlevel.checkpoint()
                release.set()
            while client._outbox._pending:
                await anyio.lowlevel.checkpoint()
        finally:
            release.set()
            await client.close()

    assert bot.visible == {99: "ANSWER"}


async def test_abandoned_cleanup_runs_once_under_race() -> None:
    started = anyio.Event()
    release = anyio.Event()
    calls = 0

    async def cleanup(_result: object) -> None:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()

    outbox = TelegramOutbox(interval_for_chat=lambda _chat_id: 0.0)
    op = OutboxOp(
        execute=lambda: _never(),
        priority=0,
        queued_at=0.0,
        chat_id=1,
        on_abandoned=cleanup,
        abandoned=True,
        result="late-message",
    )

    async with anyio.create_task_group() as tg:
        tg.start_soon(outbox._finish_abandoned, op)
        await started.wait()
        tg.start_soon(outbox._finish_abandoned, op)
        release.set()

    assert calls == 1


async def _never() -> object:
    await anyio.sleep_forever()
