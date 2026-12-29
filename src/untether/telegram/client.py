from __future__ import annotations

import itertools
import time
from collections.abc import Awaitable, Callable, Hashable
from typing import Any

import anyio
import httpx

from ..logging import get_logger
from ..transport import current_abandoned_followup, current_message_kind
from .api_models import Chat, ChatMember, File, ForumTopic, Message, Update, User
from .client_api import BotClient, HttpBotClient, SendOutcome, TelegramRetryAfter
from .outbox import (
    DELETE_PRIORITY,
    EDIT_PRIORITY,
    KEYBOARD_PRIORITY,
    SEND_PRIORITY,
    STARTING_PRIORITY,
    SUPERSEDED,
    OutboxOp,
    TelegramOutbox,
    _Superseded,
)
from .parsing import parse_incoming_update, poll_incoming
from .tap_guard import note_buttons_sent

logger = get_logger(__name__)

__all__ = [
    "BotClient",
    "TelegramClient",
    "TelegramRetryAfter",
    "is_group_chat_id",
    "parse_incoming_update",
    "poll_incoming",
]


def is_group_chat_id(chat_id: int) -> bool:
    return chat_id < 0


class TelegramClient:
    def __init__(
        self,
        token: str | None = None,
        *,
        client: BotClient | None = None,
        timeout_s: float = 120,
        http_client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
        private_chat_rps: float = 1.0,
        group_chat_rps: float = 20.0 / 60.0,
    ) -> None:
        if client is not None:
            if token is not None or http_client is not None:
                raise ValueError("Provide either token or client, not both.")
            self._client = client
        else:
            if token is None or not token:
                raise ValueError("Telegram token is empty")
            self._client = HttpBotClient(
                token,
                timeout_s=timeout_s,
                http_client=http_client,
            )
        self._clock = clock
        self._sleep = sleep
        self._private_interval = (
            0.0 if private_chat_rps <= 0 else 1.0 / private_chat_rps
        )
        self._group_interval = 0.0 if group_chat_rps <= 0 else 1.0 / group_chat_rps
        self._outbox = TelegramOutbox(
            interval_for_chat=self.interval_for_chat,
            clock=clock,
            sleep=sleep,
            on_error=self.log_request_error,
            on_outbox_error=self.log_outbox_failure,
        )
        self._seq = itertools.count()

    def interval_for_chat(self, chat_id: int | None) -> float:
        if chat_id is None:
            return self._private_interval
        if is_group_chat_id(chat_id):
            return self._group_interval
        return self._private_interval

    def log_request_error(self, request: OutboxOp, exc: Exception) -> None:
        logger.error(
            "telegram.outbox.request_failed",
            method=request.label,
            error=str(exc),
            error_type=exc.__class__.__name__,
        )

    def log_outbox_failure(self, exc: Exception) -> None:
        logger.error(
            "telegram.outbox.failed",
            error=str(exc),
            error_type=exc.__class__.__name__,
        )

    async def drop_pending_edits(self, *, chat_id: int, message_id: int) -> None:
        await self._outbox.drop_pending(key=("edit", chat_id, message_id))

    def unique_key(self, prefix: str) -> tuple[str, int]:
        return (prefix, next(self._seq))

    async def enqueue_op(
        self,
        *,
        key: Hashable,
        label: str,
        execute: Callable[[], Awaitable[Any]],
        priority: int,
        chat_id: int | None,
        wait: bool = True,
        superseded_result: Any = None,
        on_dropped: Callable[[], None] | None = None,
        on_abandoned: Callable[[object], Awaitable[None]] | None = None,
    ) -> Any:
        request = OutboxOp(
            execute=execute,
            priority=priority,
            queued_at=self._clock(),
            chat_id=chat_id,
            label=label,
            kind=current_message_kind(),
            superseded_result=superseded_result,
            on_dropped=on_dropped,
            on_abandoned=on_abandoned,
        )
        return await self._outbox.enqueue(key=key, op=request, wait=wait)

    async def flush_outbox(self, *, timeout: float = 5.0) -> None:  # noqa: ASYNC109
        """#559: drain queued outbox sends (best-effort, bounded) before close."""
        await self._outbox.flush(timeout=timeout)

    async def close(self) -> None:
        await self._outbox.close()
        await self._client.close()

    async def _call_with_retry_after(
        self,
        fn: Callable[[], Awaitable[Any]],
    ) -> Any:
        while True:
            try:
                return await fn()
            except TelegramRetryAfter as exc:
                await self._sleep(exc.retry_after)

    async def get_updates(
        self,
        offset: int | None,
        timeout_s: int = 50,
        allowed_updates: list[str] | None = None,
    ) -> list[Update] | None:
        async def execute() -> list[Update] | None:
            return await self._client.get_updates(
                offset=offset,
                timeout_s=timeout_s,
                allowed_updates=allowed_updates,
            )

        return await self._call_with_retry_after(execute)

    async def get_file(self, file_id: str) -> File | None:
        async def execute() -> File | None:
            return await self._client.get_file(file_id)

        return await self._call_with_retry_after(execute)

    async def download_file(self, file_path: str) -> bytes | None:
        async def execute() -> bytes | None:
            return await self._client.download_file(file_path)

        return await self._call_with_retry_after(execute)

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_to_message_id: int | None = None,
        disable_notification: bool | None = False,
        message_thread_id: int | None = None,
        entities: list[dict] | None = None,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        *,
        replace_message_id: int | None = None,
        wait: bool = True,
        on_failure: Callable[[SendOutcome], None] | None = None,
    ) -> Message | None:
        """``wait=False`` queues the send and returns None at once (#928).
        ``on_failure`` (#1207) runs when the queued send itself fails, even
        after its waiter has gone."""

        async def execute() -> Message | None:
            sent = await self._client.send_message(
                chat_id=chat_id,
                text=text,
                reply_to_message_id=reply_to_message_id,
                disable_notification=disable_notification,
                message_thread_id=message_thread_id,
                entities=entities,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                replace_message_id=replace_message_id,
                **({"on_failure": on_failure} if on_failure is not None else {}),
            )
            if isinstance(sent, Message):
                note_buttons_sent(
                    chat_id, sent.message_id, reply_markup, text=text, message=sent
                )
            return sent

        report_unknown = current_abandoned_followup()

        async def discard_abandoned_progress(result: object) -> None:
            # The replaced message stays: the turn still owns it, and deleting
            # it would drop a final queued as an edit of it.
            if isinstance(result, Message):
                await self.delete_message(chat_id, result.message_id, wait=False)
            elif report_unknown is not None:
                report_unknown()

        if replace_message_id is not None:
            # #1642: like the queueing itself (``TelegramOutbox.enqueue``).
            with anyio.CancelScope(shield=current_message_kind() == "final"):
                await self._outbox.drop_pending(
                    key=("edit", chat_id, replace_message_id)
                )
        result = await self.enqueue_op(
            key=(
                ("send", chat_id, replace_message_id)
                if replace_message_id is not None
                else self.unique_key("send")
            ),
            label="send_message",
            execute=execute,
            priority=SEND_PRIORITY,
            chat_id=chat_id,
            wait=wait,
            # #1286: a send the outbox drops before dispatch was never sent.
            on_dropped=(
                (lambda: on_failure("resendable")) if on_failure is not None else None
            ),
            on_abandoned=(
                discard_abandoned_progress
                if current_message_kind() == "followup_progress"
                else None
            ),
        )
        if replace_message_id is not None and result is not None:
            # #928: queue the replaced message's delete without awaiting it —
            # the caller's message has landed, and a slow delete (network
            # retry) must not hold a final's delivery past its bound.
            await self.delete_message(
                chat_id=chat_id, message_id=replace_message_id, wait=False
            )
        return result

    async def send_document(
        self,
        chat_id: int,
        filename: str,
        content: bytes,
        reply_to_message_id: int | None = None,
        message_thread_id: int | None = None,
        disable_notification: bool | None = False,
        caption: str | None = None,
        *,
        on_unsent: Callable[[], None] | None = None,
    ) -> Message | None:
        """``on_unsent``: called when the file certainly won't arrive although
        its waiter was cancelled. One still queued then is withdrawn; one on its
        way reports a failure when it ends."""

        async def report(result: object) -> None:
            if result is None and on_unsent is not None:
                on_unsent()

        self.pop_document_error(chat_id)  # an earlier upload's

        async def execute() -> Message | None:
            return await self._client.send_document(
                chat_id=chat_id,
                filename=filename,
                content=content,
                reply_to_message_id=reply_to_message_id,
                message_thread_id=message_thread_id,
                disable_notification=disable_notification,
                caption=caption,
            )

        return await self.enqueue_op(
            key=self.unique_key("send_document"),
            label="send_document",
            execute=execute,
            priority=SEND_PRIORITY,
            chat_id=chat_id,
            on_dropped=on_unsent,
            on_abandoned=report if on_unsent is not None else None,
        )

    def pop_edit_error(self, chat_id: int, message_id: int) -> str | None:
        """#598: fetch-and-clear the recorded ``editMessageText`` failure
        reason for a message, so ``transport.edit.failed`` can say WHY."""
        pop = getattr(self._client, "pop_last_api_error", None)
        if callable(pop):
            return pop("editMessageText", chat_id, message_id)
        return None

    def pop_document_error(self, chat_id: int) -> str | None:
        """Why the last ``sendDocument`` to the chat failed, if it did."""
        pop = getattr(self._client, "pop_last_api_error", None)
        return pop("sendDocument", chat_id, None) if callable(pop) else None

    def pop_unconfirmed_send(self, chat_id: int) -> bool:
        """#1029: True once if the last ``sendMessage`` to the chat ended
        with its delivery unknown (a response lost after the request left)."""
        pop = getattr(self._client, "pop_unconfirmed_send", None)
        return bool(pop(chat_id)) if callable(pop) else False

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        entities: list[dict] | None = None,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        *,
        wait: bool = True,
    ) -> Message | _Superseded | None:
        async def execute() -> Message | None:
            edited = await self._client.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                entities=entities,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                wait=wait,
            )
            if edited is not None:
                note_buttons_sent(
                    chat_id, message_id, reply_markup, text=text, message=edited
                )
            return edited

        # #598: opt this op into the SUPERSEDED disposition so a coalesced edit
        # (a newer same-key edit, or a delete/replace dropping this one) is
        # distinguishable from a real failure. The transport layer treats
        # SUPERSEDED as a benign no-op instead of logging the spurious
        # ``transport.edit.failed error=None`` warning.
        return await self.enqueue_op(
            key=("edit", chat_id, message_id),
            label="edit_message_text",
            execute=execute,
            # #1512: closing a retired plan card removes its buttons too.
            priority=KEYBOARD_PRIORITY
            if current_message_kind() in ("keyboard", "review_card")
            else STARTING_PRIORITY
            if current_message_kind() in ("starting_card", "followup_progress")
            else EDIT_PRIORITY,
            chat_id=chat_id,
            wait=wait,
            superseded_result=SUPERSEDED,
        )

    async def delete_message(
        self,
        chat_id: int,
        message_id: int,
        *,
        wait: bool = True,
    ) -> bool:
        """``wait=False`` queues the delete and returns False at once."""
        await self.drop_pending_edits(chat_id=chat_id, message_id=message_id)

        async def execute() -> bool:
            deleted = await self._client.delete_message(
                chat_id=chat_id,
                message_id=message_id,
            )
            if deleted:
                note_buttons_sent(chat_id, message_id, None, deleted=True)  # #1738
            return deleted

        return bool(
            await self.enqueue_op(
                key=("delete", chat_id, message_id),
                label="delete_message",
                execute=execute,
                priority=DELETE_PRIORITY,
                chat_id=chat_id,
                wait=wait,
            )
        )

    async def set_my_commands(
        self,
        commands: list[dict[str, Any]],
        *,
        scope: dict[str, Any] | None = None,
        language_code: str | None = None,
    ) -> bool:
        async def execute() -> bool:
            return await self._client.set_my_commands(
                commands,
                scope=scope,
                language_code=language_code,
            )

        return bool(
            await self.enqueue_op(
                key=self.unique_key("set_my_commands"),
                label="set_my_commands",
                execute=execute,
                priority=SEND_PRIORITY,
                chat_id=None,
            )
        )

    async def get_me(self) -> User | None:
        async def execute() -> User | None:
            return await self._client.get_me()

        return await self.enqueue_op(
            key=self.unique_key("get_me"),
            label="get_me",
            execute=execute,
            priority=SEND_PRIORITY,
            chat_id=None,
        )

    async def answer_callback_query(
        self,
        callback_query_id: str,
        text: str | None = None,
        show_alert: bool | None = None,
    ) -> bool:
        """Acknowledge a Telegram callback query.

        #546: callback answers are bypassed around the per-chat send outbox
        so they don't queue behind ``send_message``/``edit_message_text``
        ops. Rapid taps (e.g. approving plans in two chats inside ~2 s)
        previously saw the 2nd/3rd answer escalate from the ~220 ms HTTP
        baseline to 1.4-2.9 s because each callback also blocked on the
        ``_next_at[None]`` 1.0 s pacing bucket shared with other chat-less
        ops. Telegram does NOT rate-limit ``answerCallbackQuery`` per chat
        (it keys off callback-query-id) so the outbox pacing was always
        the wrong abstraction for this call.

        We still benefit from the underlying ``_client.answer_callback_query``'s
        retry-after handling for ``RetryAfter``; the outbox detour just adds
        latency on top of the HTTP round-trip without protecting against
        anything Telegram actually enforces here.
        """
        start = time.monotonic()
        try:
            return await self._client.answer_callback_query(
                callback_query_id=callback_query_id,
                text=text,
                show_alert=show_alert,
            )
        except TelegramRetryAfter as exc:
            # Telegram asked us to back off — re-attempt once after the
            # requested delay. If still rate-limited, fail fast: the
            # spinner will expire naturally within 30 s, and double-
            # delivery here is worse than user re-tapping.
            await self._sleep(exc.retry_after)
            try:
                return await self._client.answer_callback_query(
                    callback_query_id=callback_query_id,
                    text=text,
                    show_alert=show_alert,
                )
            except TelegramRetryAfter:
                logger.warning(
                    "telegram.answer_callback_query.retry_exhausted",
                    callback_query_id=callback_query_id,
                    total_ms=round((time.monotonic() - start) * 1000, 1),
                )
                return False
        except Exception as exc:  # noqa: BLE001 — match outbox behaviour
            logger.error(
                "telegram.answer_callback_query.failed",
                callback_query_id=callback_query_id,
                error=str(exc),
                error_type=exc.__class__.__name__,
                total_ms=round((time.monotonic() - start) * 1000, 1),
            )
            return False

    async def get_chat(self, chat_id: int) -> Chat | None:
        async def execute() -> Chat | None:
            return await self._client.get_chat(chat_id)

        return await self.enqueue_op(
            key=self.unique_key("get_chat"),
            label="get_chat",
            execute=execute,
            priority=SEND_PRIORITY,
            chat_id=chat_id,
        )

    async def get_chat_member(self, chat_id: int, user_id: int) -> ChatMember | None:
        async def execute() -> ChatMember | None:
            return await self._client.get_chat_member(chat_id, user_id)

        # #1077: a read, not a message — Telegram's per-chat send limit
        # doesn't apply. Paced in the group's bucket, the #1042 admin check
        # before a /config tap waited up to 3 s for a slot and pushed the
        # page's own edit back another 3 s, so the old page (with the old
        # "Current:") stayed up for seconds after the setting was saved.
        return await self.enqueue_op(
            key=self.unique_key("get_chat_member"),
            label="get_chat_member",
            execute=execute,
            priority=SEND_PRIORITY,
            chat_id=None,
        )

    async def create_forum_topic(self, chat_id: int, name: str) -> ForumTopic | None:
        async def execute() -> ForumTopic | None:
            return await self._client.create_forum_topic(chat_id, name)

        return await self.enqueue_op(
            key=self.unique_key("create_forum_topic"),
            label="create_forum_topic",
            execute=execute,
            priority=SEND_PRIORITY,
            chat_id=chat_id,
        )

    async def edit_forum_topic(
        self,
        chat_id: int,
        message_thread_id: int,
        name: str,
    ) -> bool:
        async def execute() -> bool:
            return await self._client.edit_forum_topic(
                chat_id,
                message_thread_id,
                name,
            )

        return bool(
            await self.enqueue_op(
                key=self.unique_key("edit_forum_topic"),
                label="edit_forum_topic",
                execute=execute,
                priority=SEND_PRIORITY,
                chat_id=chat_id,
            )
        )
