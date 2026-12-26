from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from ..directives import strip_context_lines


@dataclass(frozen=True, slots=True)
class TelegramVoice:
    file_id: str
    mime_type: str | None
    file_size: int | None
    duration: int | None
    raw: dict[str, Any]


@dataclass(frozen=True, slots=True)
class TelegramDocument:
    file_id: str
    file_name: str | None
    mime_type: str | None
    file_size: int | None
    raw: dict[str, Any]


@dataclass(frozen=True, slots=True)
class TelegramIncomingMessage:
    transport: str
    chat_id: int
    message_id: int
    text: str
    reply_to_message_id: int | None
    reply_to_text: str | None
    sender_id: int | None
    reply_reference_text: str | None = None
    reply_quote_text: str | None = None
    reply_to_is_bot: bool | None = None
    reply_to_username: str | None = None
    # #1583: the replied-to message's author id (``from.id``).
    reply_to_sender_id: int | None = None
    media_group_id: str | None = None
    thread_id: int | None = None
    is_topic_message: bool | None = None
    chat_type: str | None = None
    is_forum: bool | None = None
    voice: TelegramVoice | None = None
    document: TelegramDocument | None = None
    raw: dict[str, Any] | None = None
    update_id: int | None = None
    # #1583: set by the poll loop only when the replied-to message is this
    # bot's own (see ``routing_reply_text``).
    reply_to_is_self: bool = False
    # #243: set by the poll loop when the 🏷 line is hidden here, so a `dir:`
    # line in the replied-to text isn't Untether's (the model wrote it). Holds
    # Untether's own line for the session replied to, "" when it knows none.
    hidden_context_line: str | None = None
    # When it arrived, before any debounce or transcription; earlier than its
    # receipt when it had waited at Telegram (``parsing.arrival_time``).
    received_at: float = field(default_factory=time.monotonic, compare=False)

    @property
    def routing_reply_text(self) -> str | None:
        """The replied-to text the routing parsers (``dir:``, resume lines)
        may read: only this bot's own message, never another author's (#1583).
        Where the 🏷 line is hidden, Untether's own ``dir:`` line replaces any
        in the text (#243).
        Reply context for the prompt (#736) still uses ``reply_to_text``."""
        if not self.reply_to_is_self or self.reply_to_text is None:
            return None
        if self.hidden_context_line is None:
            return self.reply_to_text
        return f"{strip_context_lines(self.reply_to_text)}\n{self.hidden_context_line}"

    @property
    def is_private(self) -> bool:
        if self.chat_type is not None:
            return self.chat_type == "private"
        return self.chat_id > 0


@dataclass(frozen=True, slots=True)
class TelegramCallbackQuery:
    transport: str
    chat_id: int
    message_id: int
    callback_query_id: str
    data: str | None
    sender_id: int | None
    raw: dict[str, Any] | None = None
    update_id: int | None = None
    # When Untether received it (Telegram gives a tap no time of its own).
    received_at: float = field(default_factory=time.monotonic, compare=False)


TelegramIncomingUpdate = TelegramIncomingMessage | TelegramCallbackQuery
