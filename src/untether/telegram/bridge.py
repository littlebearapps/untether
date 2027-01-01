from __future__ import annotations

import inspect
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal, cast

import anyio
from pydantic import SecretStr

from ..context import RunContext
from ..interactive.buttons import without_approval
from ..logging import get_logger
from ..markdown import MarkdownFormatter, MarkdownParts
from ..model import ResumeToken
from ..progress import ProgressState, keyboard_action
from ..runner_bridge import ExecBridgeConfig, RunningTask, RunningTasks
from ..scheduler import ThreadScheduler
from ..settings import (
    TelegramFilesSettings,
    TelegramTopicsSettings,
    TelegramTransportSettings,
)
from ..transport import (
    MessageRef,
    RenderedMessage,
    SendOptions,
    Transport,
    abandoned_followup,
    current_message_kind,
)
from ..transport_runtime import TransportRuntime
from . import settings_barrier
from .client import BotClient
from .client_api import SendOutcome, classify_benign_rejection
from .outbox import SUPERSEDED
from .pending_finals import PendingFinals
from .render import MAX_BODY_CHARS, prepare_telegram, prepare_telegram_multi
from .types import TelegramCallbackQuery, TelegramIncomingMessage

if TYPE_CHECKING:
    from ..triggers.manager import TriggerManager

logger = get_logger(__name__)

__all__ = [
    "TelegramBridgeConfig",
    "TelegramPresenter",
    "TelegramTransport",
    "build_bot_commands",
    "handle_callback_cancel",
    "handle_cancel",
    "is_cancel_command",
    "run_main_loop",
    "send_with_resume",
]

CANCEL_CALLBACK_DATA = "untether:cancel"
CANCEL_MARKUP = {
    "inline_keyboard": [[{"text": "cancel", "callback_data": CANCEL_CALLBACK_DATA}]]
}
CLEAR_MARKUP = {"inline_keyboard": []}

# #1029: how far a message's Telegram ``date`` may sit outside the local
# window of the send it is matched to (clock skew, whole-second dates), how
# long a lost send stays claimable, and how many are remembered.
_UNCONFIRMED_DATE_SLACK_S = 30.0
_UNCONFIRMED_TTL_S = 48 * 3600.0
_UNCONFIRMED_MAX = 64


def _has_cancel_button(reply_markup: Any) -> bool:
    if not isinstance(reply_markup, dict):
        return False
    rows = reply_markup.get("inline_keyboard")
    if not isinstance(rows, list):
        return False
    return any(
        isinstance(button, dict) and button.get("callback_data") == CANCEL_CALLBACK_DATA
        for row in rows
        if isinstance(row, list)
        for button in row
    )


class TelegramPresenter:
    def __init__(
        self,
        *,
        formatter: MarkdownFormatter | None = None,
        message_overflow: str = "split",
    ) -> None:
        self._formatter = formatter or MarkdownFormatter()
        self._message_overflow = message_overflow

    def splitting(self) -> TelegramPresenter:
        """The same, but a long final is always split, never trimmed."""
        return TelegramPresenter(formatter=self._formatter, message_overflow="split")

    def refresh_progress_settings(self, progress: object) -> None:
        """Push a fresh ``ProgressSettings`` snapshot into the formatter (#269).

        Called per-run from the runner bridge so editing ``[progress]``
        in ``untether.toml`` applies on the next message. Per-chat
        ``/verbose`` overrides take precedence (they construct an
        override formatter on demand from the refreshed defaults).
        """
        self._formatter.refresh_from(progress)

    def render_progress(
        self,
        state: ProgressState,
        *,
        elapsed_s: float,
        label: str = "working",
        now: float | None = None,
    ) -> RenderedMessage:
        parts = self._formatter.render_progress_parts(
            state, elapsed_s=elapsed_s, label=label, now=now
        )
        text, entities = prepare_telegram(parts)
        if _is_cancelled_label(label):
            reply_markup = CLEAR_MARKUP
        else:
            # A pending action's inline keyboard (e.g. permission approval).
            # Telegram renders one keyboard per message: #1079 keeps it on
            # the oldest pending request until that is answered
            # (``progress.keyboard_action``; a Pause & Outline hold ranks
            # last, #683).
            reply_markup = CANCEL_MARKUP
            action_state = keyboard_action(state.actions)
            if action_state is not None:
                kb = action_state.action.detail.get("inline_keyboard")
                if kb and isinstance(kb, dict) and "buttons" in kb:
                    buttons = kb["buttons"]
                    if parts.request_cut:
                        buttons = without_approval(buttons)  # #1823
                        logger.info(
                            "render_progress.request_cut",
                            request_id=action_state.action.detail.get("request_id"),
                        )
                    # Merge permission buttons with cancel button
                    reply_markup = {
                        "inline_keyboard": buttons + CANCEL_MARKUP["inline_keyboard"]
                    }
                    logger.info(
                        "render_progress.inline_keyboard_found",
                        action_id=action_state.action.id,
                        buttons=len(buttons),
                        # #822: which request / tool the keyboard is for.
                        request_id=action_state.action.detail.get("request_id"),
                        tool_name=action_state.action.detail.get("tool_name"),
                    )
        return RenderedMessage(
            text=text,
            extra={"entities": entities, "reply_markup": reply_markup},
        )

    def render_final(
        self,
        state: ProgressState,
        *,
        elapsed_s: float,
        status: str,
        answer: str,
    ) -> RenderedMessage:
        parts = self._formatter.render_final_parts(
            state, elapsed_s=elapsed_s, status=status, answer=answer
        )
        if self._message_overflow == "split":
            payloads = prepare_telegram_multi(parts, max_body_chars=MAX_BODY_CHARS)
            text, entities = payloads[0]
            extra = {"entities": entities, "reply_markup": CLEAR_MARKUP}
            if len(payloads) > 1:
                followups = [
                    RenderedMessage(
                        text=followup_text,
                        extra={
                            "entities": followup_entities,
                            "reply_markup": CLEAR_MARKUP,
                        },
                    )
                    for followup_text, followup_entities in payloads[1:]
                ]
                extra["followups"] = followups
            return RenderedMessage(text=text, extra=extra)
        text, entities = prepare_telegram(parts)
        return RenderedMessage(
            text=text,
            extra={"entities": entities, "reply_markup": CLEAR_MARKUP},
        )


def _is_cancelled_label(label: str) -> bool:
    stripped = label.strip()
    if stripped.startswith("`") and stripped.endswith("`") and len(stripped) >= 2:
        stripped = stripped[1:-1]
    # #1412: a trigger's time-limit stop is a finished run too.
    return stripped.lower() in {"cancelled", "stopped: time limit"}


def bot_id_from_token(token: str) -> int | None:
    """The bot's own user id: the part of a Bot API token before ``:``
    (#1583). Never log the token."""
    head, sep, _ = token.partition(":")
    return int(head) if sep and head.isdigit() else None


@dataclass(slots=True)
class TelegramBridgeConfig:
    """Runtime Telegram-bridge configuration.

    Unfrozen as of rc4 (#286) so that hot-reload can update voice, files,
    ``allowed_user_ids``, ``show_resume_line``, and timing settings without
    a restart. Fields that remain architectural (``bot``, ``runtime``,
    ``chat_id``, ``session_mode``, ``topics``, ``chat_ids``, ``exec_cfg``)
    keep their initial values; ``chat_ids`` in particular is populated from
    the projects table at startup and is not exposed via the transport
    settings hot-reload path. Use :meth:`update_from` to apply reloaded
    transport settings.
    """

    bot: BotClient
    runtime: TransportRuntime
    chat_id: int
    startup_msg: str
    exec_cfg: ExecBridgeConfig
    session_mode: Literal["stateless", "chat"] = "stateless"
    show_resume_line: bool = True
    # #775: global default follow-up mode (hot-reloads).
    followup_mode: Literal["queue", "steer"] = "queue"
    voice_transcription: bool = False
    voice_max_bytes: int = 10 * 1024 * 1024
    voice_transcription_model: str = "gpt-4o-mini-transcribe"
    voice_transcription_base_url: str | None = None
    # #378: SecretStr ferries the key without leaking it through repr/log.
    voice_transcription_api_key: SecretStr | None = None
    # #638: optional ISO-639-1 hint forwarded to the transcription API.
    voice_transcription_language: str | None = None
    # #691: optional vocabulary-bias prompt forwarded to the STT API.
    voice_transcription_prompt: str | None = None
    voice_show_transcription: bool = True
    # #381: CIDR/IP allowlist strings for the voice base_url SSRF check.
    voice_transcription_url_allowlist: tuple[str, ...] = ()
    forward_coalesce_s: float = 1.0
    media_group_debounce_s: float = 1.0
    allowed_user_ids: tuple[int, ...] = ()
    # #377: `allow_any_user=True` is the explicit opt-in for an open bot.
    # Mirrors `TelegramTransportSettings.allow_any_user` so the loop can
    # log on every boot (telegram/loop.py:security.allow_any_user).
    allow_any_user: bool = False
    # #388: only the run's originator may answer its approvals (opt-in).
    approval_originator_only: bool = False
    # #1583: this bot's user id (token prefix; getMe's id when not given).
    bot_id: int | None = None
    # #1589 / #1133: host operators and approvers; empty = no restriction.
    admin_user_ids: tuple[int, ...] = ()
    approver_user_ids: tuple[int, ...] = ()
    files: TelegramFilesSettings = field(default_factory=TelegramFilesSettings)
    chat_ids: tuple[int, ...] | None = None
    topics: TelegramTopicsSettings = field(default_factory=TelegramTopicsSettings)
    trigger_config: dict | None = None
    # rc4 (#269/#285): trigger_manager is assigned after construction once the
    # trigger settings have been parsed; commands read it via CommandContext.
    trigger_manager: TriggerManager | None = None

    def update_from(self, settings: TelegramTransportSettings) -> None:
        """Apply a reloaded Transport settings object to this config.

        Only fields that are safe to hot-reload are updated. Architectural
        fields (``bot``, ``runtime``, ``chat_id``, ``session_mode``,
        ``topics``, ``exec_cfg``) stay at their initial values. ``topics``
        specifically cannot change at runtime because it affects state
        store initialisation.
        """
        self.show_resume_line = bool(settings.show_resume_line)
        self.followup_mode = settings.followup_mode
        self.voice_transcription = bool(settings.voice_transcription)
        self.voice_max_bytes = int(settings.voice_max_bytes)
        self.voice_transcription_model = settings.voice_transcription_model
        self.voice_transcription_base_url = settings.voice_transcription_base_url
        self.voice_transcription_api_key = settings.voice_transcription_api_key
        self.voice_transcription_language = settings.voice_transcription_language
        self.voice_transcription_prompt = settings.voice_transcription_prompt
        self.voice_show_transcription = bool(settings.voice_show_transcription)
        self.voice_transcription_url_allowlist = tuple(
            settings.voice_transcription_url_allowlist
        )
        self.forward_coalesce_s = float(settings.forward_coalesce_s)
        self.media_group_debounce_s = float(settings.media_group_debounce_s)
        self.allowed_user_ids = tuple(settings.allowed_user_ids)
        self.allow_any_user = bool(settings.allow_any_user)
        self.approval_originator_only = bool(settings.approval_originator_only)
        self.admin_user_ids = tuple(settings.admin_user_ids)
        self.approver_user_ids = tuple(settings.approver_user_ids)
        self.files = settings.files


class TelegramTransport:
    def __init__(
        self, bot: BotClient, *, wall_clock: Callable[[], float] = time.time
    ) -> None:
        self._bot = bot
        self._wall_clock = wall_clock
        # #1029: chats whose latest send ended with its delivery unknown.
        self._unconfirmed_chats: set[int] = set()
        # #1029: (chat_id, sent_from, sent_until) of each cancel-button
        # message that may exist in a chat without Untether knowing its id.
        self._unconfirmed_progress: deque[tuple[int, float, float]] = deque(
            maxlen=_UNCONFIRMED_MAX
        )
        # #1207: finals that certainly failed, sent again once Telegram is back.
        self.pending_finals = PendingFinals(wall_clock=wall_clock)

    def _final_keeper(
        self,
        *,
        chat_id: int,
        chunks: Callable[[], list[RenderedMessage]],
        state: dict[str, bool],
        reply_to_message_id: int | None,
        message_thread_id: int | None,
        replace_message_id: int | None,
        notify: bool,
        after: list[RenderedMessage],
    ) -> dict[str, Any]:
        """#1207: ``send_message`` kwargs that keep a final's unsent
        ``chunks()`` when its send certainly failed and is worth repeating
        (never sent, or an HTTP 5xx). The outbox op reports it when it runs,
        so it is kept even after the waiter was cut short (#928). Sets
        ``state["kept"]``. ``after``: the chunks behind this one; a review card
        among them learns that a part is missing, however the send ended."""
        if current_message_kind() != "final":
            return {}

        def keep(outcome: SendOutcome) -> None:
            for chunk in after:
                self._if_incomplete(chunk)
            if outcome != "resendable":
                return
            state["kept"] = True
            self.pending_finals.add(
                chat_id=chat_id,
                chunks=chunks(),
                reply_to_message_id=reply_to_message_id,
                thread_id=message_thread_id,
                replace_message_id=replace_message_id,
                notify=notify,
            )

        return {"on_failure": keep}

    def pop_unconfirmed_send(self, channel_id: int | str) -> bool:
        """#1029: True once if the latest ``send`` to the chat returned
        ``None`` although Telegram may have posted the message.

        The response was lost after the request left (a read timeout). The
        Bot API has no idempotency key and no way to look a message up, so
        the outcome stays unknown: the caller may send a replacement, never
        assume either way."""
        chat_id = cast(int, channel_id)
        if chat_id in self._unconfirmed_chats:
            self._unconfirmed_chats.discard(chat_id)
            return True
        return False

    def claim_unconfirmed_progress(
        self, channel_id: int | str, message_date: object
    ) -> bool:
        """#1029: is this untracked message the copy of a lost progress send?

        ``message_date`` is the Telegram ``date`` of a message whose cancel
        button was tapped and that no run owns. It matches when a progress
        send to the chat was in flight at that moment and ended with its
        delivery unknown. A match is consumed: one lost send, one message."""
        if isinstance(message_date, bool) or not isinstance(message_date, int):
            return False
        if message_date <= 0:  # an inaccessible (too old) message
            return False
        chat_id = cast(int, channel_id)
        cutoff = self._wall_clock() - _UNCONFIRMED_TTL_S
        while self._unconfirmed_progress and self._unconfirmed_progress[0][2] < cutoff:
            self._unconfirmed_progress.popleft()
        for entry in self._unconfirmed_progress:
            entry_chat, sent_from, sent_until = entry
            if entry_chat != chat_id:
                continue
            if (
                sent_from - _UNCONFIRMED_DATE_SLACK_S
                <= message_date
                <= sent_until + _UNCONFIRMED_DATE_SLACK_S
            ):
                self._unconfirmed_progress.remove(entry)
                return True
        return False

    def _note_send_failed(
        self, *, chat_id: int, reply_markup: Any, sent_from: float
    ) -> bool:
        """#1029: record a failed send whose delivery is unknown."""
        pop = getattr(self._bot, "pop_unconfirmed_send", None)
        if not callable(pop) or not pop(chat_id):
            return False
        self._unconfirmed_chats.add(chat_id)
        if _has_cancel_button(reply_markup):
            self._unconfirmed_progress.append((chat_id, sent_from, self._wall_clock()))
        return True

    @staticmethod
    def _extract_followups(message: RenderedMessage) -> list[RenderedMessage]:
        followups = message.extra.get("followups")
        if not isinstance(followups, list):
            return []
        return [item for item in followups if isinstance(item, RenderedMessage)]

    @staticmethod
    def _followup_params(
        followup: RenderedMessage,
        *,
        chat_id: int,
        reply_to_message_id: int | None,
        message_thread_id: int | None,
        notify: bool,
    ) -> dict[str, Any]:
        return {
            "chat_id": chat_id,
            "text": followup.text,
            "entities": followup.extra.get("entities"),
            "parse_mode": followup.extra.get("parse_mode"),
            "reply_markup": followup.extra.get("reply_markup"),
            "reply_to_message_id": reply_to_message_id,
            "message_thread_id": message_thread_id,
            "disable_notification": not notify,
        }

    @staticmethod
    def _edit_followup_route(message: RenderedMessage) -> dict[str, Any]:
        """Where an edited message's follow-up chunks are sent."""
        return {
            "reply_to_message_id": cast(
                int | None, message.extra.get("followup_reply_to_message_id")
            ),
            "message_thread_id": cast(
                int | None, message.extra.get("followup_thread_id")
            ),
            "notify": bool(message.extra.get("followup_notify", True)),
        }

    @staticmethod
    def _if_incomplete(chunk: RenderedMessage) -> RenderedMessage:
        """What to send for *chunk* when one before it didn't arrive."""
        hook = chunk.extra.get("on_incomplete")
        return hook() if callable(hook) else chunk

    @staticmethod
    def _as_it_goes_out(chunk: RenderedMessage) -> RenderedMessage:
        """#1962: what *chunk* says by now; kept like that if its send fails."""
        hook = chunk.extra.get("at_send")
        return (hook() if callable(hook) else None) or chunk

    async def _send_followups(
        self,
        *,
        chat_id: int,
        followups: list[RenderedMessage],
        reply_to_message_id: int | None,
        message_thread_id: int | None,
        notify: bool,
    ) -> None:
        route = {
            "chat_id": chat_id,
            "reply_to_message_id": reply_to_message_id,
            "message_thread_id": message_thread_id,
            "notify": notify,
        }
        lost = False
        followups = list(followups)
        for index, followup in enumerate(followups):
            followup = followups[index] = self._as_it_goes_out(followup)
            if lost:
                followup = self._if_incomplete(followup)
            # #1207: a failed chunk keeps itself and the rest (sent in order
            # by the redelivery); once the rest are queued, only itself.
            state = {"split": False, "kept": False}
            keep = self._final_keeper(
                chat_id=chat_id,
                chunks=lambda i=index, st=state: (
                    [followups[i]] if st["split"] else followups[i:]
                ),
                state=state,
                reply_to_message_id=reply_to_message_id,
                message_thread_id=message_thread_id,
                replace_message_id=None,
                notify=notify,
                after=followups[index + 1 :],
            )
            try:
                sent = await self._bot.send_message(
                    **self._followup_params(followup, **route), **keep
                )
                if sent is None and state["kept"]:
                    return
                lost = lost or sent is None
                await self._note_followup_sent(
                    followup, chat_id, sent, message_thread_id
                )
            except anyio.get_cancelled_exc_class():
                # #928: a bounded caller (the early final delivery) cut the
                # send short. This chunk is already queued; queue the rest
                # too, or the final would silently end part-way.
                state["split"] = True
                rest = followups[index + 1 :]
                if lost:
                    rest = [self._if_incomplete(chunk) for chunk in rest]
                await self._queue_followups(followups=rest, **route)
                raise
            except Exception as exc:  # noqa: BLE001
                lost = True
                logger.warning(
                    "transport.followup.failed",
                    chat_id=chat_id,
                    error=str(exc),
                    error_type=exc.__class__.__name__,
                )

    @staticmethod
    async def _note_followup_sent(
        followup: RenderedMessage,
        chat_id: int,
        sent: Any,
        thread_id: int | None,
    ) -> None:
        """#1074: a chunk may ask where it landed (``extra["on_sent"]``, called
        with its ``MessageRef``), e.g. a review card a later run retires."""
        hook = followup.extra.get("on_sent")
        message_id = getattr(sent, "message_id", None)
        if not callable(hook) or not isinstance(message_id, int):
            return
        sent_thread = getattr(sent, "message_thread_id", None)
        try:
            result = hook(
                MessageRef(
                    channel_id=chat_id,
                    message_id=message_id,
                    thread_id=sent_thread if sent_thread is not None else thread_id,
                )
            )
            if inspect.isawaitable(result):
                await result  # #1506: e.g. close a card retired while queued
        except Exception:  # noqa: BLE001 — bookkeeping never fails a send
            logger.debug("transport.followup.on_sent_failed", exc_info=True)

    async def _queue_followups(
        self,
        *,
        chat_id: int,
        followups: list[RenderedMessage],
        reply_to_message_id: int | None,
        message_thread_id: int | None,
        notify: bool,
    ) -> None:
        """#928: hand ``followups`` to the outbox in order without awaiting
        delivery. Runs while the caller is being cancelled, so it is shielded
        — queueing is immediate, it never waits on the network."""
        if not followups:
            return
        logger.warning(
            "transport.followups.queued_on_cancel",
            chat_id=chat_id,
            count=len(followups),
        )
        with anyio.CancelScope(shield=True):
            for index, followup in enumerate(followups):
                followup = self._as_it_goes_out(followup)
                keep = self._final_keeper(
                    chat_id=chat_id,
                    chunks=lambda f=followup: [f],
                    state={},
                    reply_to_message_id=reply_to_message_id,
                    message_thread_id=message_thread_id,
                    replace_message_id=None,
                    notify=notify,
                    after=followups[index + 1 :],
                )
                try:
                    await self._bot.send_message(
                        **self._followup_params(
                            followup,
                            chat_id=chat_id,
                            reply_to_message_id=reply_to_message_id,
                            message_thread_id=message_thread_id,
                            notify=notify,
                        ),
                        wait=False,
                        **keep,
                    )
                except Exception as exc:  # noqa: BLE001
                    for chunk in followups[index + 1 :]:
                        self._if_incomplete(chunk)
                    logger.warning(
                        "transport.followup.failed",
                        chat_id=chat_id,
                        error=str(exc),
                        error_type=exc.__class__.__name__,
                    )

    async def flush_outbox(self, *, timeout: float = 5.0) -> None:  # noqa: ASYNC109
        """#559: drain queued outbox sends (best-effort, bounded) before close."""
        await self._bot.flush_outbox(timeout=timeout)

    async def close(self) -> None:
        await self._bot.close()

    async def send(
        self,
        *,
        channel_id: int | str,
        message: RenderedMessage,
        options: SendOptions | None = None,
    ) -> MessageRef | None:
        chat_id = cast(int, channel_id)
        reply_to_message_id: int | None = None
        replace_message_id: int | None = None
        message_thread_id: int | None = None
        notify = True
        if options is not None:
            reply_to_message_id = (
                cast(int, options.reply_to.message_id)
                if options.reply_to is not None
                else None
            )
            replace_message_id = (
                cast(int, options.replace.message_id)
                if options.replace is not None
                else None
            )
            notify = options.notify
            message_thread_id = (
                cast(int | None, options.thread_id)
                if options.thread_id is not None
                else None
            )
        else:
            reply_to_message_id = cast(
                int | None,
                message.extra.get("followup_reply_to_message_id"),
            )
            message_thread_id = cast(
                int | None,
                message.extra.get("followup_thread_id"),
            )
            notify = bool(message.extra.get("followup_notify", True))
        followups = self._extract_followups(message)
        self._unconfirmed_chats.discard(chat_id)
        sent_from = self._wall_clock()
        # #1207: a failed first chunk keeps the whole final; once the
        # follow-ups are queued on their own (cancelled waiter), only itself.
        state = {"split": False, "kept": False}
        keep = self._final_keeper(
            chat_id=chat_id,
            chunks=lambda: [message] if state["split"] else [message, *followups],
            state=state,
            reply_to_message_id=reply_to_message_id,
            message_thread_id=message_thread_id,
            replace_message_id=replace_message_id,
            notify=notify,
            after=followups,
        )

        def note_abandoned_unconfirmed() -> None:
            self._note_send_failed(
                chat_id=chat_id,
                reply_markup=message.extra.get("reply_markup"),
                sent_from=sent_from,
            )

        try:
            with abandoned_followup(note_abandoned_unconfirmed):
                sent = await self._bot.send_message(
                    chat_id=chat_id,
                    text=message.text,
                    entities=message.extra.get("entities"),
                    parse_mode=message.extra.get("parse_mode"),
                    reply_markup=message.extra.get("reply_markup"),
                    reply_to_message_id=reply_to_message_id,
                    message_thread_id=message_thread_id,
                    replace_message_id=replace_message_id,
                    disable_notification=not notify,
                    **keep,
                )
        except anyio.get_cancelled_exc_class():
            if current_message_kind() != "followup_progress":
                # #928: the first chunk is queued and still goes out — so
                # must the rest of a multi-chunk message.
                state["split"] = True
                await self._queue_followups(
                    chat_id=chat_id,
                    followups=followups,
                    reply_to_message_id=reply_to_message_id,
                    message_thread_id=message_thread_id,
                    notify=notify,
                )
            raise
        if sent is None:
            delivery_unknown = self._note_send_failed(
                chat_id=chat_id,
                reply_markup=message.extra.get("reply_markup"),
                sent_from=sent_from,
            )
            logger.warning(
                "transport.send.failed",
                kind=current_message_kind(),
                chat_id=chat_id,
                reply_to_message_id=reply_to_message_id,
                text_len=len(message.text) if message.text else 0,
                # #1029: True = Telegram may have posted it all the same.
                delivery_unknown=delivery_unknown,
                pending_saved=state["kept"],
            )
            return None
        if followups:
            await self._send_followups(
                chat_id=chat_id,
                followups=followups,
                reply_to_message_id=reply_to_message_id,
                message_thread_id=message_thread_id,
                notify=notify,
            )
        message_id = sent.message_id
        thread_id = (
            sent.message_thread_id
            if sent.message_thread_id is not None
            else message_thread_id
        )
        return MessageRef(
            channel_id=chat_id,
            message_id=message_id,
            raw=sent,
            thread_id=thread_id,
        )

    async def edit(
        self, *, ref: MessageRef, message: RenderedMessage, wait: bool = True
    ) -> MessageRef | None:
        chat_id = cast(int, ref.channel_id)
        message_id = cast(int, ref.message_id)
        entities = message.extra.get("entities")
        parse_mode = message.extra.get("parse_mode")
        reply_markup = message.extra.get("reply_markup")
        followups = self._extract_followups(message)
        try:
            edited = await self._bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=message.text,
                entities=entities,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                wait=wait,
            )
        except anyio.get_cancelled_exc_class():
            if current_message_kind() != "followup_progress":
                # #928: the edit is queued and still lands — so must the
                # rest of a multi-chunk message (see ``send``).
                await self._queue_followups(
                    chat_id=chat_id,
                    followups=followups,
                    **self._edit_followup_route(message),
                )
            raise
        if edited is SUPERSEDED:
            # #598: a newer same-key edit (or a delete/replace) coalesced this
            # one out of the outbox before dispatch — the message ends in the
            # winning op's state, so this is a benign no-op, NOT a failure. A
            # superseded op resolves without any HTTP call (hence no recorded
            # api_error), which previously surfaced as the spurious
            # ``transport.edit.failed error=None`` warning.
            logger.debug(
                "transport.edit.superseded",
                chat_id=chat_id,
                message_id=message_id,
                has_reply_markup=reply_markup is not None,
            )
            # #1803: marked, for a caller that needs its own text to be shown.
            return replace(ref, raw=SUPERSEDED)
        if edited is None:
            if wait:
                # #598: attach the recorded failure reason — previously the
                # Telegram description was only visible in a separate,
                # uncorrelated telegram.api_error line, making this warning
                # undiagnosable from logs.
                reason: str | None = None
                pop = getattr(self._bot, "pop_edit_error", None)
                if callable(pop):
                    reason = pop(chat_id, message_id)
                if (
                    classify_benign_rejection("editMessageText", reason, message_id)
                    == "not_modified"
                ):
                    # #598/#364 family: Telegram rejects edits whose text AND
                    # markup match the current message — the edit's intent is
                    # already satisfied, so this is a no-op, not a failure.
                    # #746: the one shared classifier (case-insensitive).
                    logger.info(
                        "transport.edit.noop",
                        chat_id=chat_id,
                        message_id=message_id,
                        has_reply_markup=reply_markup is not None,
                    )
                    return ref
                logger.warning(
                    "transport.edit.failed",
                    kind=current_message_kind(),
                    chat_id=chat_id,
                    message_id=message_id,
                    has_reply_markup=reply_markup is not None,
                    error=reason,
                )
                return None
            logger.debug(
                "transport.edit.queued", chat_id=chat_id, message_id=message_id
            )
            return ref
        if followups:
            await self._send_followups(
                chat_id=chat_id,
                followups=followups,
                **self._edit_followup_route(message),
            )
        message_id = edited.message_id
        thread_id = (
            edited.message_thread_id
            if edited.message_thread_id is not None
            else ref.thread_id
        )
        return MessageRef(
            channel_id=chat_id,
            message_id=message_id,
            raw=edited,
            thread_id=thread_id,
        )

    async def drop_pending_edit(self, *, ref: MessageRef) -> None:
        """#1812: drop an edit of *ref* that hasn't been sent yet, if any."""
        drop = getattr(self._bot, "drop_pending_edits", None)
        if callable(drop):
            await drop(
                chat_id=cast(int, ref.channel_id), message_id=cast(int, ref.message_id)
            )

    async def delete(self, *, ref: MessageRef) -> bool:
        try:
            return await self._bot.delete_message(
                chat_id=cast(int, ref.channel_id),
                message_id=cast(int, ref.message_id),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "transport.delete.failed",
                kind=current_message_kind(),
                chat_id=ref.channel_id,
                message_id=ref.message_id,
                error=str(exc),
                error_type=exc.__class__.__name__,
            )
            return False


async def send_plain(
    transport: Transport,
    *,
    chat_id: int,
    user_msg_id: int,
    text: str,
    notify: bool = True,
    thread_id: int | None = None,
) -> MessageRef | None:
    settings_barrier.written()
    reply_to = MessageRef(channel_id=chat_id, message_id=user_msg_id)
    rendered_text, entities = prepare_telegram(MarkdownParts(header=text))
    return await transport.send(
        channel_id=chat_id,
        message=RenderedMessage(text=rendered_text, extra={"entities": entities}),
        options=SendOptions(reply_to=reply_to, notify=notify, thread_id=thread_id),
    )


def build_bot_commands(
    runtime: TransportRuntime,
    *,
    include_file: bool = True,
    include_topics: bool = False,
):
    from .commands import build_bot_commands as _build

    return _build(
        runtime,
        include_file=include_file,
        include_topics=include_topics,
    )


def is_cancel_command(text: str) -> bool:
    from .commands import is_cancel_command as _is_cancel_command

    return _is_cancel_command(text)


async def handle_cancel(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    running_tasks: RunningTasks,
    scheduler: ThreadScheduler | None = None,
    *,
    dropped_pending: bool = False,
) -> None:
    from .commands import handle_cancel as _handle_cancel

    await _handle_cancel(
        cfg, msg, running_tasks, scheduler, dropped_pending=dropped_pending
    )


async def handle_callback_cancel(
    cfg: TelegramBridgeConfig,
    query: TelegramCallbackQuery,
    running_tasks: RunningTasks,
    scheduler: ThreadScheduler | None = None,
) -> None:
    from .commands import handle_callback_cancel as _handle_callback_cancel

    await _handle_callback_cancel(cfg, query, running_tasks, scheduler)


async def send_with_resume(
    cfg: TelegramBridgeConfig,
    enqueue: Callable[
        [
            int,
            int,
            str,
            ResumeToken,
            RunContext | None,
            int | None,
            tuple[int, int | None] | None,
            MessageRef | None,
        ],
        Awaitable[None],
    ],
    running_task: RunningTask,
    chat_id: int,
    user_msg_id: int,
    thread_id: int | None,
    session_key: tuple[int, int | None] | None,
    text: str,
) -> None:
    from .loop import send_with_resume as _send_with_resume

    await _send_with_resume(
        cfg,
        enqueue,
        running_task,
        chat_id,
        user_msg_id,
        thread_id,
        session_key,
        text,
    )


async def run_main_loop(
    cfg: TelegramBridgeConfig,
    poller=None,
    *,
    watch_config: bool | None = None,
    default_engine_override: str | None = None,
    transport_id: str | None = None,
    transport_config: TelegramTransportSettings | None = None,
) -> None:
    from .loop import run_main_loop as _run_main_loop

    if poller is None:
        await _run_main_loop(
            cfg,
            watch_config=watch_config,
            default_engine_override=default_engine_override,
            transport_id=transport_id,
            transport_config=transport_config,
        )
    else:
        await _run_main_loop(
            cfg,
            poller=poller,
            watch_config=watch_config,
            default_engine_override=default_engine_override,
            transport_id=transport_id,
            transport_config=transport_config,
        )
