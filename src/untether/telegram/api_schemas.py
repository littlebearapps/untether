"""Msgspec models for Telegram Bot API payloads (subset used by untether).

Derived from telegram-api.html in the repository.
"""

from __future__ import annotations

from typing import Any

import msgspec

__all__ = [
    "CallbackQuery",
    "CallbackQueryMessage",
    "Chat",
    "ChatMember",
    "Document",
    "File",
    "ForumTopic",
    "Message",
    "MessageReply",
    "PhotoSize",
    "Sticker",
    "TextQuote",
    "Update",
    "User",
    "Video",
    "Voice",
    "decode_update",
    "decode_updates",
]


class User(msgspec.Struct, forbid_unknown_fields=False):
    id: int
    is_bot: bool | None = None
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None


class Chat(msgspec.Struct, forbid_unknown_fields=False):
    id: int
    type: str
    title: str | None = None
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    is_forum: bool | None = None


class PhotoSize(msgspec.Struct, forbid_unknown_fields=False):
    file_id: str
    width: int
    height: int
    file_size: int | None = None


class Document(msgspec.Struct, forbid_unknown_fields=False):
    file_id: str
    file_name: str | None = None
    mime_type: str | None = None
    file_size: int | None = None


class Video(msgspec.Struct, forbid_unknown_fields=False):
    file_id: str
    file_name: str | None = None
    mime_type: str | None = None
    file_size: int | None = None


class Voice(msgspec.Struct, forbid_unknown_fields=False):
    file_id: str
    duration: int | None = None
    mime_type: str | None = None
    file_size: int | None = None


class Sticker(msgspec.Struct, forbid_unknown_fields=False):
    file_id: str
    file_size: int | None = None


class MessageReply(msgspec.Struct, forbid_unknown_fields=False):
    message_id: int
    text: str | None = None
    caption: str | None = None
    from_: User | None = msgspec.field(default=None, name="from")


class TextQuote(msgspec.Struct, forbid_unknown_fields=False):
    text: str


class Message(msgspec.Struct, forbid_unknown_fields=False):
    message_id: int
    chat: Chat
    message_thread_id: int | None = None
    from_: User | None = msgspec.field(default=None, name="from")
    date: int | None = None  # #1462: Unix time (UTC) Telegram stamped
    text: str | None = None
    caption: str | None = None
    reply_to_message: MessageReply | None = None
    quote: TextQuote | None = None
    forward_from: User | None = None
    forward_from_chat: Chat | None = None
    forward_from_message_id: int | None = None
    forward_sender_name: str | None = None
    forward_signature: str | None = None
    forward_date: int | None = None
    media_group_id: str | None = None
    is_automatic_forward: bool | None = None
    is_topic_message: bool | None = None
    voice: Voice | None = None
    document: Document | None = None
    video: Video | None = None
    photo: list[PhotoSize] | None = None
    sticker: Sticker | None = None


class CallbackQueryMessage(msgspec.Struct, forbid_unknown_fields=False):
    message_id: int
    chat: Chat
    # #1029: when Telegram posted the message (0 if it is inaccessible).
    date: int | None = None
    # #1738: a plan outline replies to its run's progress card.
    reply_to_message: MessageReply | None = None
    # #1753: the forum topic the button is in. Without ``is_topic_message`` the
    # thread id is a reply-chain root, not a topic.
    message_thread_id: int | None = None
    is_topic_message: bool | None = None
    # #1935: to take the buttons off a card and leave the rest as it is.
    text: str | None = None
    entities: list[dict[str, Any]] | None = None
    reply_markup: dict[str, Any] | None = None


class CallbackQuery(msgspec.Struct, forbid_unknown_fields=False):
    id: str
    from_: User = msgspec.field(name="from")
    message: CallbackQueryMessage | None = None
    data: str | None = None


class Update(msgspec.Struct, forbid_unknown_fields=False):
    update_id: int
    message: Message | None = None
    callback_query: CallbackQuery | None = None


class File(msgspec.Struct, forbid_unknown_fields=False):
    file_path: str


class ChatMember(msgspec.Struct, forbid_unknown_fields=False):
    status: str
    can_manage_topics: bool | None = None


class ForumTopic(msgspec.Struct, forbid_unknown_fields=False):
    message_thread_id: int


_UPDATE_DECODER = msgspec.json.Decoder(Update)
_UPDATES_DECODER = msgspec.json.Decoder(list[Update])


def decode_update(payload: str | bytes) -> Update:
    return _UPDATE_DECODER.decode(payload)


def decode_updates(payload: str | bytes) -> list[Update]:
    return _UPDATES_DECODER.decode(payload)
