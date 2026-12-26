from __future__ import annotations

import json
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import replace

import anyio
import msgspec

from ..logging import _redact_text, get_logger
from .api_schemas import (
    CallbackQuery,
    Document,
    Message,
    PhotoSize,
    Sticker,
    Update,
    Video,
)
from .client_api import BotClient
from .types import (
    TelegramCallbackQuery,
    TelegramDocument,
    TelegramIncomingMessage,
    TelegramIncomingUpdate,
    TelegramVoice,
)

logger = get_logger(__name__)


# How far back a message's own date may move its arrival. Short, as a wrong
# clock here would otherwise make every message look old.
_MAX_WAITED_S = 60.0


def arrival_time(date: int | None, polled_at: float) -> float:
    """When a message arrived (monotonic): when its batch was received, or
    earlier when it had been waiting at Telegram, by its whole-second *date*."""
    if date is None:
        return polled_at
    waited = (time.time() - (time.monotonic() - polled_at)) - (date + 1)
    return polled_at - min(max(waited, 0.0), _MAX_WAITED_S)


def parse_incoming_update(
    update: Update,
    *,
    chat_id: int | None = None,
    chat_ids: set[int] | None = None,
    polled_at: float | None = None,
) -> TelegramIncomingUpdate | None:
    """*polled_at*: when Telegram handed over the batch this update came in; a
    later one of the batch is parsed only once the ones before are handled."""
    parsed = _parse_update(update, chat_id=chat_id, chat_ids=chat_ids)
    if parsed is None or polled_at is None:
        return parsed
    date = update.message.date if update.message is not None else None
    return replace(parsed, received_at=arrival_time(date, polled_at))


def _parse_update(
    update: Update, *, chat_id: int | None, chat_ids: set[int] | None
) -> TelegramIncomingUpdate | None:
    if update.message is not None:
        return _parse_incoming_message(
            update.message,
            update_id=update.update_id,
            chat_id=chat_id,
            chat_ids=chat_ids,
        )
    if update.callback_query is not None:
        return _parse_callback_query(
            update.callback_query,
            update_id=update.update_id,
            chat_id=chat_id,
            chat_ids=chat_ids,
        )
    return None


def _parse_incoming_message(
    msg: Message,
    *,
    update_id: int | None = None,
    chat_id: int | None = None,
    chat_ids: set[int] | None = None,
) -> TelegramIncomingMessage | None:
    raw_text = msg.text
    caption = msg.caption
    text = raw_text if raw_text is not None else caption
    if text is None:
        text = ""
    file_command = False
    stripped = text.lstrip()
    if stripped.startswith("/"):
        token = stripped.split(maxsplit=1)[0]
        file_command = token.startswith("/file")
    voice_payload: TelegramVoice | None = None
    if msg.voice is not None:
        voice_payload = TelegramVoice(
            file_id=msg.voice.file_id,
            mime_type=msg.voice.mime_type,
            file_size=msg.voice.file_size,
            duration=msg.voice.duration,
            raw=msgspec.to_builtins(msg.voice),
        )
        if raw_text is None and caption is None:
            text = ""
    document_payload: TelegramDocument | None = None
    if msg.document is not None:
        document_payload = _document_from_media(msg.document)
    if document_payload is None and msg.video is not None:
        document_payload = _document_from_media(msg.video)
    if document_payload is None:
        best = _best_photo(msg.photo)
        if best is not None:
            document_payload = _document_from_photo(best)
    if document_payload is None and file_command and msg.sticker is not None:
        document_payload = _document_from_sticker(msg.sticker)
    has_text = raw_text is not None or caption is not None
    if not has_text and voice_payload is None and document_payload is None:
        return None
    msg_chat_id = msg.chat.id
    chat_type = msg.chat.type
    is_forum = msg.chat.is_forum
    allowed = chat_ids
    if allowed is None and chat_id is not None:
        allowed = {chat_id}
    if allowed is not None and msg_chat_id not in allowed:
        logger.debug(
            "message.dropped", chat_id=msg_chat_id, reason="not_in_allowed_chats"
        )
        return None
    reply = msg.reply_to_message
    reply_to_message_id = reply.message_id if reply is not None else None
    reply_to_text = reply.text if reply is not None else None
    reply_reference_text = reply_to_text
    if reply_reference_text is None and reply is not None:
        reply_reference_text = reply.caption
    reply_quote_text = msg.quote.text if msg.quote is not None else None
    reply_to_is_bot = (
        reply.from_.is_bot if reply is not None and reply.from_ is not None else None
    )
    reply_to_username = (
        reply.from_.username if reply is not None and reply.from_ is not None else None
    )
    reply_to_sender_id = (
        reply.from_.id if reply is not None and reply.from_ is not None else None
    )
    sender_id = msg.from_.id if msg.from_ is not None else None
    media_group_id = msg.media_group_id
    thread_id = msg.message_thread_id
    is_topic_message = msg.is_topic_message
    if thread_id is not None and reply_to_message_id == thread_id:
        reply_to_message_id = None
        reply_to_text = None
        reply_reference_text = None
        reply_quote_text = None
        reply_to_is_bot = None
        reply_to_username = None
        reply_to_sender_id = None
    return TelegramIncomingMessage(
        transport="telegram",
        chat_id=msg_chat_id,
        message_id=msg.message_id,
        text=text,
        reply_to_message_id=reply_to_message_id,
        reply_to_text=reply_to_text,
        reply_reference_text=reply_reference_text,
        reply_quote_text=reply_quote_text,
        reply_to_is_bot=reply_to_is_bot,
        reply_to_username=reply_to_username,
        reply_to_sender_id=reply_to_sender_id,
        sender_id=sender_id,
        media_group_id=media_group_id,
        thread_id=thread_id,
        is_topic_message=is_topic_message,
        chat_type=chat_type,
        is_forum=is_forum,
        voice=voice_payload,
        document=document_payload,
        raw=msgspec.to_builtins(msg),
        update_id=update_id,
    )


def _parse_callback_query(
    query: CallbackQuery,
    *,
    update_id: int | None = None,
    chat_id: int | None = None,
    chat_ids: set[int] | None = None,
) -> TelegramCallbackQuery | None:
    callback_id = query.id
    msg = query.message
    if msg is None:
        return None
    msg_chat_id = msg.chat.id
    allowed = chat_ids
    if allowed is None and chat_id is not None:
        allowed = {chat_id}
    if allowed is not None and msg_chat_id not in allowed:
        logger.debug(
            "callback.dropped", chat_id=msg_chat_id, reason="not_in_allowed_chats"
        )
        return None
    data = query.data
    sender_id = query.from_.id if query.from_ is not None else None
    return TelegramCallbackQuery(
        transport="telegram",
        chat_id=msg_chat_id,
        message_id=msg.message_id,
        callback_query_id=callback_id,
        data=data,
        sender_id=sender_id,
        raw=msgspec.to_builtins(query),
        update_id=update_id,
    )


def _best_photo(photos: list[PhotoSize] | None) -> PhotoSize | None:
    if not photos:
        return None
    best = None
    best_score = -1
    for item in photos:
        size = item.file_size
        score = size if size is not None else item.width * item.height
        if score > best_score:
            best_score = score
            best = item
    return best


def _document_from_media(media: Document | Video) -> TelegramDocument:
    return TelegramDocument(
        file_id=media.file_id,
        file_name=media.file_name,
        mime_type=media.mime_type,
        file_size=media.file_size,
        raw=msgspec.to_builtins(media),
    )


def _document_from_photo(photo: PhotoSize) -> TelegramDocument:
    return TelegramDocument(
        file_id=photo.file_id,
        file_name=None,
        mime_type=None,
        file_size=photo.file_size,
        raw=msgspec.to_builtins(photo),
    )


def _document_from_sticker(sticker: Sticker) -> TelegramDocument:
    return TelegramDocument(
        file_id=sticker.file_id,
        file_name=None,
        mime_type=None,
        file_size=sticker.file_size,
        raw=msgspec.to_builtins(sticker),
    )


def emit_approval_ingress(
    upd: Update, allowed: set[int] | None, user_ids: Iterable[int] | None
) -> None:
    """#1462: one JSON line on stdout for each reply message an allowed user
    sends in an allowed chat, written only here (the getUpdates loop), so a
    trigger prompt or an agent shell can't produce one. Its own JSON line
    whatever the log format, since an outside reader (Auditor Toolkit's
    deploy approvals) parses it. No ``user_ids``: nothing is written."""
    msg = upd.message
    if msg is None or msg.reply_to_message is None or msg.from_ is None:
        return
    if user_ids is None or msg.from_.id not in set(user_ids):
        return
    if allowed is not None and msg.chat.id not in allowed:
        return
    record = {
        "event": "approval.ingress",
        "update_id": upd.update_id,
        "from_id": msg.from_.id,
        "chat_id": msg.chat.id,
        "reply_to_message_id": msg.reply_to_message.message_id,
        # Verbatim; the shared redactor only masks credential shapes.
        "text": _redact_text(msg.text) if msg.text is not None else None,
        "date": msg.date,
    }
    try:
        print(json.dumps(record, ensure_ascii=False), file=sys.stdout, flush=True)
    except (OSError, ValueError):  # a closed stdout must never stop polling
        logger.debug("approval.ingress.write_failed", exc_info=True)


async def poll_incoming(
    bot: BotClient,
    *,
    chat_id: int | None = None,
    chat_ids: Iterable[int] | Callable[[], Iterable[int]] | None = None,
    offset: int | None = None,
    sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
    on_offset_advanced: Callable[[int], None] | None = None,
    on_poll_ok: Callable[[], None] | None = None,
    user_ids: Callable[[], Iterable[int]] | None = None,
) -> AsyncIterator[TelegramIncomingUpdate]:
    while True:
        updates = await bot.get_updates(
            offset=offset,
            timeout_s=50,
            allowed_updates=["message", "callback_query"],
        )
        if updates is None:
            logger.info("loop.get_updates.failed")
            await sleep(2)
            continue
        if on_poll_ok is not None:
            # #1207: Telegram answers again — lost finals can go out now.
            on_poll_ok()
        polled_at = time.monotonic()
        logger.debug("loop.updates", updates=updates)
        resolved_chat_ids = chat_ids() if callable(chat_ids) else chat_ids
        allowed = set(resolved_chat_ids) if resolved_chat_ids is not None else None
        if allowed is None and chat_id is not None:
            allowed = {chat_id}
        for upd in updates:
            offset = upd.update_id + 1
            emit_approval_ingress(
                upd, allowed, user_ids() if user_ids is not None else None
            )
            msg = parse_incoming_update(upd, chat_ids=allowed, polled_at=polled_at)
            if msg is not None:
                yield msg
            # Record offset *after* the consumer has handled (or skipped)
            # the update, so a crash between yield and persist replays the
            # update on next start instead of swallowing it. #309 CodeRabbit
            # feedback (#287). The debounced writer batches these anyway.
            if on_offset_advanced is not None:
                on_offset_advanced(upd.update_id)
