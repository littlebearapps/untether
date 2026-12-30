from __future__ import annotations

import sys
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, cast

import anyio

from ...commands import CommandContext, CommandResult, get_command, is_callback_only
from ...config import ConfigError
from ...context import RunContext
from ...interactive.questions import (
    ask_flow_for_callback,
    parse_ask_callback,
)
from ...logging import get_logger
from ...model import EngineId, ResumeToken
from ...runner_bridge import RunningTasks, _utf16_len, register_ephemeral_message
from ...runners.run_options import EngineRunOptions
from ...scheduler import ThreadScheduler
from ...transport import MessageRef, RenderedMessage, SendOptions
from ...utils.antigravity_plan import answer_index, card_is_over
from ...utils.error_display import user_safe_error
from .. import arrival_order, settings_barrier
from ..bridge import send_plain
from ..chat_prefs import ChatPrefsNotSaved
from ..files import split_command_args
from ..tap_guard import (
    NEW_REQUEST_TOAST,
    new_request_tapped,
    note_card_tapped,
    note_notice,
)
from ..types import TelegramCallbackQuery, TelegramIncomingMessage
from .executor import _TelegramCommandExecutor

if TYPE_CHECKING:
    from ..bridge import TelegramBridgeConfig

logger = get_logger(__name__)

# #1068: the reply to a typed button-only command (``/agy_plan``, ``/aq``…).
CALLBACK_ONLY_TEXT = (
    "That command only works through the buttons on Untether's messages, "
    "so there's nothing to do here."
)

# #1924: the reply to an answer that waits for a settings command.
SETTINGS_FIRST_TOAST = "Your settings change comes first, then your answer…"
_WAITING_TAPS: set[tuple[int, int]] = set()  # (chat, card)

# #418: Telegram caps a document caption at 1024 characters (UTF-16 units).
_CAPTION_MAX = 1024
# #418: our own bound on a command attachment (Telegram allows 50 MB). The
# outbox is one serial worker, so a multi-MB upload stalls every chat's
# progress edits for its whole duration; bigger files fall back to text.
_DOCUMENT_MAX_BYTES = 10 * 1024 * 1024


def _fit_caption(text: str, limit: int = _CAPTION_MAX) -> str:
    """Cut *text* to at most *limit* UTF-16 units, ending with ``…`` if cut."""
    if _utf16_len(text) <= limit:
        return text
    cut = text[: limit - 1]
    while cut and _utf16_len(cut) > limit - 1:
        cut = cut[:-1]
    return cut + "…"


async def _send_command_attachment(
    cfg: TelegramBridgeConfig,
    executor: _TelegramCommandExecutor,
    *,
    chat_id: int,
    thread_id: int | None,
    command_id: str,
    result: CommandResult,
    reply_to: MessageRef | None,
) -> None:
    """#418: deliver ``result.attachment`` as a document via the outbox-queued
    ``cfg.bot.send_document``, falling back to a text reply when the file is
    too large or the upload fails."""
    attachment = result.attachment
    assert attachment is not None
    size = len(attachment.content)
    fallback = attachment.fallback_text or result.text
    if size > _DOCUMENT_MAX_BYTES:
        logger.warning(
            "command.attachment_too_large",
            command=command_id,
            chat_id=chat_id,
            filename=attachment.filename,
            size_bytes=size,
            max_bytes=_DOCUMENT_MAX_BYTES,
        )
        await executor.send(fallback, reply_to=reply_to, notify=result.notify)
        return
    sent = await cfg.bot.send_document(
        chat_id=chat_id,
        filename=attachment.filename,
        content=attachment.content,
        reply_to_message_id=reply_to.message_id if reply_to is not None else None,
        message_thread_id=thread_id,
        disable_notification=not result.notify,
        caption=_fit_caption(result.text) if result.text else None,
    )
    if sent is None:
        logger.warning(
            "command.attachment_failed",
            command=command_id,
            chat_id=chat_id,
            filename=attachment.filename,
            size_bytes=size,
        )
        await executor.send(fallback, reply_to=reply_to, notify=result.notify)
        return
    logger.info(
        "command.attachment_sent",
        command=command_id,
        chat_id=chat_id,
        filename=attachment.filename,
        size_bytes=size,
    )


def _parse_callback_data(data: str) -> tuple[str, str]:
    """Parse callback data into command_id and args_text.

    Format: command_id:args... -> (command_id, args...)
    """
    parts = data.split(":", 1)
    command_id = parts[0].lower()
    if not command_id:
        logger.warning("callback.parse_failed", data=data[:64])
    args_text = parts[1] if len(parts) > 1 else ""
    return command_id, args_text


def _early_answer_toast(
    backend: object,
    args_text: str,
    chat_id: int,
    claim_owner: str | None = None,
) -> str | None:
    """Call a backend's ``early_answer_toast`` hook, passing the chat it fired in.

    #715: the toast is chosen from registry state (is there a live flow? was
    one just answered?), and that state is per-chat — so a hook that cannot
    see which chat tapped can only answer globally, and in a fleet running
    concurrent chats it answers about someone else's run.

    #685: ``claim_owner`` (the callback query id) lets a hook reserve the
    request synchronously, before the first ``await`` of the dispatch, so two
    concurrent taps can't both toast success. A hook that reserves must also
    expose ``release_early_claim(owner)``; the dispatch ``finally`` calls it.

    ``early_answer_toast`` is an internal duck-typed hook, not part of the
    ``CommandBackend`` Protocol, so a backend may still carry an older
    ``(args_text, *, channel_id)`` or ``(args_text)`` signature. Fall back to
    them rather than letting a ``TypeError`` escape: this runs before
    ``backend.handle`` inside the dispatch ``try``, and an exception here would
    take out the whole callback — a strictly worse outcome than a slightly
    less specific toast.
    """
    hook = getattr(backend, "early_answer_toast", None)
    if hook is None:
        return None
    if claim_owner is not None:
        try:
            return hook(args_text, channel_id=chat_id, claim_owner=claim_owner)
        except TypeError:
            pass
    try:
        return hook(args_text, channel_id=chat_id)
    except TypeError:
        return hook(args_text)


def _defers_answer(backend: object, args_text: str) -> bool:
    """#1281: a backend may answer some taps after ``handle`` instead, with
    the toast ``pop_late_toast(owner)`` returns for what it actually did."""
    hook = getattr(backend, "defers_answer", None)
    try:
        return bool(hook(args_text)) if hook is not None else False
    except Exception:  # noqa: BLE001
        return False


def _pop_late_toast(backend: object, owner: str | None) -> str | None:
    """#1281: the toast a deferred tap is answered with. Never raises."""
    pop = getattr(backend, "pop_late_toast", None)
    if pop is None or owner is None:
        return None
    try:
        return pop(owner)
    except Exception:  # noqa: BLE001
        return None


def _release_early_claim(backend: object, owner: str | None) -> None:
    """Release any claim ``owner``'s early toast reserved (#685). Never raises."""
    if backend is None or owner is None:
        return
    release = getattr(backend, "release_early_claim", None)
    if release is None:
        return
    try:
        release(owner)
    except Exception:  # noqa: BLE001
        logger.debug("callback.release_claim_failed", exc_info=True)


# #1042: shown when a backend's own ``admin_gate`` hook fails — the gate
# fails closed rather than letting the change through unchecked.
_ADMIN_GATE_UNAVAILABLE = "failed to verify permissions for this change."


async def _admin_gate_refusal(
    cfg: TelegramBridgeConfig,
    backend: object,
    *,
    command_id: str,
    args_text: str,
    chat_id: int,
    sender_id: int | None,
    is_private: bool,
    source: str,
) -> str | None:
    """Refusal text when this invocation needs a group admin, else ``None``.

    #1042: a backend that changes chat or host settings exposes
    ``admin_gate(args_text)``, returning an ``AdminGate`` for an invocation
    that changes something and ``None`` for one that only reads or navigates.
    Both entry paths — a typed command and a button tap — call this before the
    backend runs, so the two cannot drift apart. The check is the one the
    settings text commands use (``check_admin_or_private_ids``): private chats
    pass, a group needs ``creator`` / ``administrator``, and an unknown sender,
    a failed member lookup or a failing hook is refused.
    """
    hook = getattr(backend, "admin_gate", None)
    if hook is None:
        return None
    from .overrides import (
        HOST_ADMIN_DENIED,
        PermissionDecision,
        check_admin_or_private_ids,
    )

    failed_text = _ADMIN_GATE_UNAVAILABLE
    try:
        gate = hook(args_text)
        if gate is None:
            return None
        failed_text = gate.failed_member
        if gate.host_wide and cfg.admin_user_ids:
            # #1589: the host's operators decide, in every chat.
            decision = (
                PermissionDecision(allowed=True)
                if sender_id in cfg.admin_user_ids
                else PermissionDecision(
                    allowed=False,
                    error_text=HOST_ADMIN_DENIED,
                    reason="not_host_admin",
                )
            )
        elif not gate.group_admin:
            return None
        else:
            decision = await check_admin_or_private_ids(
                cfg,
                chat_id=chat_id,
                sender_id=sender_id,
                is_private=is_private,
                missing_sender=gate.missing_sender,
                failed_member=gate.failed_member,
                denied=gate.denied,
            )
    except Exception as exc:  # noqa: BLE001 — fail closed, never fail open
        logger.warning(
            "command.admin_check_failed",
            command=command_id,
            chat_id=chat_id,
            sender_id=sender_id,
            source=source,
            error_type=exc.__class__.__name__,
        )
        decision = PermissionDecision(
            allowed=False, error_text=failed_text, reason="lookup_failed"
        )
    if decision.allowed:
        return None
    logger.warning(
        "command.admin_required",
        command=command_id,
        chat_id=chat_id,
        sender_id=sender_id,
        source=source,
        reason=decision.reason,
    )
    return decision.error_text or _ADMIN_GATE_UNAVAILABLE


def _callback_is_private(msg: TelegramCallbackQuery) -> bool:
    """Whether a button tap came from a private chat.

    Mirrors ``TelegramIncomingMessage.is_private``: the chat type Telegram
    reported when there is one, else the id's sign (only users have positive
    chat ids).
    """
    raw = msg.raw if isinstance(msg.raw, dict) else {}
    message = raw.get("message")
    chat = message.get("chat") if isinstance(message, dict) else None
    chat_type = chat.get("type") if isinstance(chat, dict) else None
    if isinstance(chat_type, str):
        return chat_type == "private"
    return msg.chat_id > 0


async def _dispatch_command(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    text: str,
    command_id: str,
    args_text: str,
    running_tasks: RunningTasks,
    scheduler: ThreadScheduler,
    on_thread_known: Callable[[ResumeToken, anyio.Event], Awaitable[None]] | None,
    stateful_mode: bool,
    default_engine_override: EngineId | None,
    engine_overrides_resolver: Callable[[EngineId], Awaitable[EngineRunOptions | None]]
    | None,
    *,
    ambient_context: RunContext | None = None,
) -> None:
    allowlist = cfg.runtime.allowlist
    chat_id = msg.chat_id
    user_msg_id = msg.message_id
    reply_ref = (
        MessageRef(
            channel_id=chat_id,
            message_id=msg.reply_to_message_id,
            thread_id=msg.thread_id,
        )
        if msg.reply_to_message_id is not None
        else None
    )
    executor = _TelegramCommandExecutor(
        exec_cfg=cfg.exec_cfg,
        runtime=cfg.runtime,
        running_tasks=running_tasks,
        scheduler=scheduler,
        on_thread_known=on_thread_known,
        engine_overrides_resolver=engine_overrides_resolver,
        chat_id=chat_id,
        user_msg_id=user_msg_id,
        thread_id=msg.thread_id,
        show_resume_line=cfg.show_resume_line,
        stateful_mode=stateful_mode,
        default_engine_override=default_engine_override,
    )
    message_ref = MessageRef(
        channel_id=chat_id,
        message_id=user_msg_id,
        thread_id=msg.thread_id,
        sender_id=msg.sender_id,
        raw=msg.raw,
    )
    logger.info("command.dispatch", command=command_id, chat_id=chat_id)
    try:
        backend = get_command(command_id, allowlist=allowlist, required=False)
    except ConfigError as exc:
        # #201: don't send raw exception text to Telegram (may include paths,
        # URLs, or exception class names).
        await executor.send(
            f"error: {user_safe_error(exc, fallback='command lookup failed')}",
            reply_to=message_ref,
            notify=True,
        )
        return
    if backend is None:
        logger.warning(
            "command.unknown_command",
            command=command_id,
            chat_id=chat_id,
        )
        return
    if is_callback_only(backend):
        # #1068: e.g. `/agy_plan` typed (or tapped in an old command menu).
        # Its handler expects button data, so never run it on typed text.
        logger.debug("command.callback_only_typed", command=command_id, chat_id=chat_id)
        await executor.send(CALLBACK_ONLY_TEXT, reply_to=message_ref, notify=False)
        return
    try:
        plugin_config = cfg.runtime.plugin_config(command_id)
    except ConfigError as exc:
        await executor.send(
            f"error: {user_safe_error(exc, fallback='plugin config error')}",
            reply_to=message_ref,
            notify=True,
        )
        return
    # #1042: a settings change in a group needs an admin, as the settings
    # text commands do. Same gate as the button path below.
    refusal = await _admin_gate_refusal(
        cfg,
        backend,
        command_id=command_id,
        args_text=args_text,
        chat_id=chat_id,
        sender_id=msg.sender_id,
        is_private=msg.is_private,
        source="command",
    )
    if refusal is not None:
        await executor.send(refusal, reply_to=message_ref, notify=True)
        return
    ctx = CommandContext(
        command=command_id,
        text=text,
        args_text=args_text,
        args=split_command_args(args_text),
        message=message_ref,
        reply_to=reply_ref,
        reply_text=msg.reply_to_text,
        config_path=cfg.runtime.config_path,
        plugin_config=plugin_config,
        runtime=cfg.runtime,
        executor=executor,
        trigger_manager=cfg.trigger_manager,
        default_chat_id=cfg.chat_id,
        file_deny_globs=tuple(cfg.files.deny_globs),
        default_engine_override=default_engine_override,  # #950
        ambient_context=ambient_context,
    )
    try:
        result = await backend.handle(ctx)
    except Exception as exc:
        fields = {
            "command": command_id,
            "error": str(exc),
            "error_type": exc.__class__.__name__,
        }
        if isinstance(exc, ChatPrefsNotSaved):
            # #1373: an unreadable prefs file is an expected, reported refusal
            logger.warning("command.failed", **fields)
        else:
            logger.exception("command.failed", **fields)
        # #201: user sees a sanitised summary; full exception is in the
        # structlog record above (including error_type).
        await executor.send(
            f"error: {user_safe_error(exc, fallback='command failed')}",
            reply_to=message_ref,
            notify=True,
        )
        return
    logger.debug("command.executed", command=command_id, chat_id=chat_id)
    if result is not None:
        if result.skip_reply:
            reply_to = None
        elif result.reply_to is not None:
            reply_to = result.reply_to
        else:
            reply_to = message_ref
        if result.attachment is not None:
            await _send_command_attachment(
                cfg,
                executor,
                chat_id=chat_id,
                thread_id=msg.thread_id,
                command_id=command_id,
                result=result,
                reply_to=reply_to,
            )
            return
        msg: RenderedMessage | str = result.text
        if result.parse_mode is not None:
            msg = RenderedMessage(
                text=result.text, extra={"parse_mode": result.parse_mode}
            )
        await executor.send(msg, reply_to=reply_to, notify=result.notify)


def _sender_refusal(
    cfg: TelegramBridgeConfig,
    msg: TelegramCallbackQuery,
    command_id: str,
    args_text: str,
) -> str | None:
    """What to tell the sender of a tap who may not make it, else None. A tap
    that waits is checked again: the config can be another by then (#1133)."""
    from ..approval_originator import (
        APPROVER_COMMAND_IDS,
        NOT_APPROVER_TEXT,
        NOT_ORIGINATOR_TEXT,
        callback_originator_mismatch,
    )

    # In group chats, nobody else presses a user's approval buttons (#192).
    if (
        cfg.allowed_user_ids
        and msg.sender_id is not None
        and msg.sender_id not in cfg.allowed_user_ids
    ):
        logger.warning(
            "callback.sender_not_allowed",
            chat_id=msg.chat_id,
            sender_id=msg.sender_id,
            command=command_id,
        )
        return "Not authorised"
    # #1133: opt-in approver list. Applies to runs with no originator too.
    if (
        cfg.approver_user_ids
        and command_id in APPROVER_COMMAND_IDS
        and msg.sender_id not in cfg.approver_user_ids
    ):
        logger.warning(
            "callback.not_approver",
            chat_id=msg.chat_id,
            command=command_id,
            sender_id=msg.sender_id,
        )
        return NOT_APPROVER_TEXT
    # #388: opt-in "only the originator can approve".
    if cfg.approval_originator_only and (
        mismatch := callback_originator_mismatch(
            command_id, args_text, msg.chat_id, msg.sender_id
        )
    ):
        logger.warning(
            "callback.not_originator",
            chat_id=msg.chat_id,
            command=command_id,
            request_id=mismatch[0],
            sender_id=msg.sender_id,
            originator_id=mismatch[1],
        )
        return NOT_ORIGINATOR_TEXT
    return None


async def _dispatch_callback(
    cfg: TelegramBridgeConfig,
    msg: TelegramCallbackQuery,
    command_id: str,
    args_text: str,
    thread_id: int | None,
    running_tasks: RunningTasks,
    scheduler: ThreadScheduler,
    on_thread_known: Callable[[ResumeToken, anyio.Event], Awaitable[None]] | None,
    stateful_mode: bool,
    default_engine_override: EngineId | None,
    callback_query_id: str | None = None,
    *,
    ambient_context_resolver: Callable[[], Awaitable[RunContext | None]] | None = None,
) -> None:
    """Dispatch a callback query to a command backend.

    ``ambient_context_resolver`` (#997) looks up the chat/topic's ambient run
    context for ``CommandContext.ambient_context`` — after the early answer,
    so it never delays clearing the button spinner.
    """
    from ..approval_originator import (
        APPROVER_COMMAND_IDS,
        mode_refusal,
        settings_refusal,
    )

    # Before the early answer, which reserves a claim and toasts "Approved".
    if refused := _sender_refusal(cfg, msg, command_id, args_text):
        arrival_order.answer_settled()  # #1948
        if callback_query_id is not None:
            await cfg.bot.answer_callback_query(callback_query_id, text=refused)
        return

    if command_id in APPROVER_COMMAND_IDS:
        if new_request_tapped(
            msg.chat_id,
            msg.message_id,
            msg.data,
            arrived=msg.received_at,
            thread_id=thread_id,
        ):
            # #1833 / #1817: nobody can have read what this would answer.
            logger.info(
                "callback.new_request_held",
                chat_id=msg.chat_id,
                message_id=msg.message_id,
                command=command_id,
            )
            arrival_order.answer_settled()  # #1948
            if callback_query_id is not None:
                await cfg.bot.answer_callback_query(
                    callback_query_id, text=NEW_REQUEST_TOAST
                )
            return
        # #1738: every approval, question and plan button, on every engine,
        # whatever the tap turns out to do. Before the first await, so the
        # next tap can't get in ahead of it.
        outlined = ((msg.raw or {}).get("message") or {}).get("reply_to_message")
        note_card_tapped(
            msg.chat_id,
            msg.message_id,
            msg.data,
            card_id=outlined["message_id"] if outlined else None,
            arrived=msg.received_at,
        )

    flow = ask_flow_for_callback(args_text, msg.chat_id) if command_id == "aq" else None
    # #1922: an answer on Codex's own question card starts a run, in the chat's mode.
    starts_run = command_id == "agy_plan" and (
        answer_index(args_text.partition(":")[0]) is not None
    )
    waited = False
    if flow is not None or starts_run:
        refusal = None
        card = (msg.chat_id, msg.message_id)
        again = card in _WAITING_TAPS
        if (starts_run or (flow is not None and flow.steer_uuid is not None)) and (
            again or settings_barrier.pending_before(msg.chat_id, sys.maxsize)
        ):
            # #1850: every settings command in flight was sent before the tap.
            waited = True
            if again:
                arrival_order.answer_beaten()  # #1948
            _WAITING_TAPS.add(card)
            try:
                # #1924: now, as Telegram takes no reply to a tap after 15 s.
                if callback_query_id is not None:
                    await cfg.bot.answer_callback_query(
                        callback_query_id, text=SETTINGS_FIRST_TOAST
                    )
                if again:
                    return  # the first tap on this card is still waiting
                refusal = settings_refusal(
                    await settings_barrier.wait_before(
                        msg.chat_id, sys.maxsize, waiter="answer"
                    )
                ) or _sender_refusal(cfg, msg, command_id, args_text)  # as it is now
            finally:
                if not again:
                    _WAITING_TAPS.discard(card)
        if refusal is None and flow is not None:
            refusal = mode_refusal(flow.request_id, chat_id=msg.chat_id)
        if waited and (command := arrival_order.answer_dropped()):
            refusal = arrival_order.answer_dropped_notice(command)
        if refusal is not None:
            if waited:
                await send_plain(
                    cfg.exec_cfg.transport,
                    chat_id=msg.chat_id,
                    user_msg_id=msg.message_id,
                    text=refusal,
                    thread_id=thread_id,
                )
            elif callback_query_id is not None:
                await cfg.bot.answer_callback_query(
                    callback_query_id, text=refusal, show_alert=True
                )
            return

    allowlist = cfg.runtime.allowlist
    chat_id = msg.chat_id
    user_msg_id = msg.message_id
    executor = _TelegramCommandExecutor(
        exec_cfg=cfg.exec_cfg,
        runtime=cfg.runtime,
        running_tasks=running_tasks,
        scheduler=scheduler,
        on_thread_known=on_thread_known,
        engine_overrides_resolver=None,
        chat_id=chat_id,
        user_msg_id=user_msg_id,
        thread_id=thread_id,
        show_resume_line=cfg.show_resume_line,
        stateful_mode=stateful_mode,
        default_engine_override=default_engine_override,
    )
    message_ref = MessageRef(
        channel_id=chat_id,
        message_id=user_msg_id,
        thread_id=thread_id,
        sender_id=msg.sender_id,
        raw=msg.raw,
    )
    dispatch_start = time.monotonic()
    logger.info("callback.dispatch", command=command_id, chat_id=chat_id)
    _answered = waited
    backend: object | None = None

    # #247: instrument the early-answer path so we can observe actual latency
    # to Telegram's answerCallbackQuery in the field. `BotResponseTimeoutError`
    # on the caller's client happens when we don't answer inside Telegram's
    # 30-second window; the early-answer branch is intended to cover this by
    # firing before backend.handle() runs its slow work (e.g. claude_control
    # writes to the Claude PTY stdin). Log the measured HTTP round-trip as
    # INFO so staging grep can distinguish "we were fast, Telegram was slow"
    # from "we were slow."
    async def _answer_callback(text: str | None = None, *, early: bool = False) -> None:
        nonlocal _answered
        if callback_query_id is not None and not _answered:
            # #546: latency_ms now isolates the HTTP round-trip alone — as of
            # rc19, ``answer_callback_query`` no longer queues behind the
            # per-chat send outbox. The ``queue_wait_ms=0`` field is kept
            # explicit so monitoring dashboards can confirm the queue path
            # was indeed bypassed; if a regression accidentally routes
            # callback answers through the outbox again, this stays at 0
            # and a separate ``telegram.outbox.op.completed`` debug line
            # would appear instead.
            start = time.monotonic()
            await cfg.bot.answer_callback_query(callback_query_id, text=text)
            _answered = True
            now = time.monotonic()
            logger.info(
                "callback.answered",
                command=command_id,
                chat_id=chat_id,
                latency_ms=round((now - start) * 1000, 1),
                queue_wait_ms=0.0,
                total_ms=round((now - dispatch_start) * 1000, 1),
                early=early,
                has_toast=text is not None,
            )

    try:
        try:
            backend = get_command(command_id, allowlist=allowlist, required=False)
        except ConfigError as exc:
            await _answer_callback(
                user_safe_error(exc, fallback="callback lookup failed")
            )
            return
        if backend is None:
            logger.warning(
                "callback.unknown_command",
                command=command_id,
                chat_id=chat_id,
            )
            return
        try:
            plugin_config = cfg.runtime.plugin_config(command_id)
        except ConfigError as exc:
            await _answer_callback(user_safe_error(exc, fallback="plugin config error"))
            return
        # #1042: a settings change in a group needs an admin. Checked before
        # the early answer, whose toast announces the change as done; a
        # refused tap is answered with the refusal and nothing runs.
        refusal = await _admin_gate_refusal(
            cfg,
            backend,
            command_id=command_id,
            args_text=args_text,
            chat_id=chat_id,
            sender_id=msg.sender_id,
            is_private=_callback_is_private(msg),
            source="callback",
        )
        if refusal is not None:
            await _answer_callback(refusal)
            return
        # Early callback answering: clear the Telegram spinner immediately.
        # #247: the early-answer branch MUST run before backend.handle() so
        # answerCallbackQuery reaches Telegram before any blocking control-
        # response work. The instrumentation inside _answer_callback records
        # latency_ms (HTTP round-trip) and total_ms (time since dispatch
        # entry); the `early=True` flag lets us split the metric by branch
        # when grepping.
        toast: str | None = None
        if (
            getattr(backend, "answer_early", False)
            and callback_query_id is not None
            and not _defers_answer(backend, args_text)
        ):
            toast = _early_answer_toast(
                backend, args_text, chat_id, claim_owner=callback_query_id
            )
            if toast not in getattr(backend, "accepted_toasts", ()):
                arrival_order.answer_beaten()  # #1948
            # Always answer early when the backend opts in, even if the toast
            # is None — clearing the spinner before backend.handle() is the
            # whole point. A None toast just means no toast text will appear.
            await _answer_callback(toast, early=True)

        toast = toast if waited else None
        ambient_context: RunContext | None = None
        if ambient_context_resolver is not None:
            try:
                ambient_context = await ambient_context_resolver()
            except Exception as exc:  # noqa: BLE001 — a tap must still be handled
                logger.warning(
                    "callback.ambient_context_failed",
                    command=command_id,
                    chat_id=chat_id,
                    error_type=exc.__class__.__name__,
                )

        if waited and command_id == "aq":  # its run can stop at any time
            toast = _early_answer_toast(backend, args_text, chat_id)
        if (
            toast is not None
            and toast not in getattr(backend, "accepted_toasts", ())
            # Its handler takes the buttons off, and the card says why.
            and not (starts_run and card_is_over(args_text.partition(":")[2], chat_id))
        ):
            # #1924: this toast would say why, but the tap had its reply.
            why = f"{toast[:1].lower()}{toast[1:]}"
            await send_plain(
                cfg.exec_cfg.transport,
                chat_id=chat_id,
                user_msg_id=user_msg_id,
                text=f"Your answer wasn't sent: {why}.",
                thread_id=thread_id,
            )
            return

        # For callbacks, text is the full callback data and args come from parsing
        text = msg.data or ""
        ctx = CommandContext(
            command=command_id,
            text=text,
            args_text=args_text,
            args=split_command_args(args_text),
            message=message_ref,
            reply_to=None,  # Callback queries don't have reply context
            reply_text=None,
            config_path=cfg.runtime.config_path,
            plugin_config=plugin_config,
            runtime=cfg.runtime,
            executor=executor,
            trigger_manager=cfg.trigger_manager,
            default_chat_id=cfg.chat_id,
            file_deny_globs=tuple(cfg.files.deny_globs),
            callback_query_id=callback_query_id,
            ambient_context=ambient_context,  # #997
            received_at=msg.received_at,
            card=(msg.raw or {}).get("message"),  # #1935
        )
        try:
            result = await backend.handle(ctx)
        except Exception as exc:
            logger.exception(
                "callback.failed",
                command=command_id,
                error=str(exc),
                error_type=exc.__class__.__name__,
            )
            await _answer_callback(user_safe_error(exc, fallback="callback failed"))
            return
        logger.debug("callback.executed", command=command_id, chat_id=chat_id)
        if result is not None and result.attachment is not None:
            # #418: attachments are delivered for text commands only.
            logger.debug(
                "command.attachment_ignored",
                command=command_id,
                chat_id=chat_id,
                filename=result.attachment.filename,
            )
        if result is not None:
            cb_msg: RenderedMessage | str = result.text
            if result.parse_mode is not None:
                cb_msg = RenderedMessage(
                    text=result.text, extra={"parse_mode": result.parse_mode}
                )
            rendered = (
                cb_msg
                if isinstance(cb_msg, RenderedMessage)
                else RenderedMessage(text=cb_msg)
            )
            if result.skip_reply:
                # Send without reply_to — bypass executor default which
                # would reply to the callback's message (possibly deleted).
                sent_ref = await cfg.exec_cfg.transport.send(
                    channel_id=chat_id,
                    message=rendered,
                    options=SendOptions(notify=result.notify, thread_id=thread_id),
                )
            else:
                if result.reply_to is not None:
                    reply_to = result.reply_to
                else:
                    reply_to = message_ref
                sent_ref = await executor.send(
                    cb_msg, reply_to=reply_to, notify=result.notify
                )
            # Register feedback message for cleanup when the run finishes.
            if sent_ref is not None and callback_query_id is not None:
                register_ephemeral_message(chat_id, user_msg_id, sent_ref)
                if (
                    command_id == "aq"
                    and (asked := parse_ask_callback(args_text)).action == "other"
                ):
                    # #1817: a reply to "Type your answer" is for this question.
                    flow = ask_flow_for_callback(args_text, chat_id)
                    request_id = asked.request_id or (flow and flow.request_id)
                    if request_id:  # an old button names none
                        note_notice(
                            chat_id,
                            cast(int, sent_ref.message_id),
                            request_id,
                            asked.question or 0,
                        )
    finally:
        # #685: a claim the early toast reserved must never outlive this
        # callback — even when handle raised or was cancelled.
        _release_early_claim(backend, callback_query_id)
        await _answer_callback(_pop_late_toast(backend, callback_query_id))
