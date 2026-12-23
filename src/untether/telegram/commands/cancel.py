from __future__ import annotations

import time
from typing import TYPE_CHECKING

from ...logging import get_logger
from ...progress import ProgressTracker
from ...runner_bridge import (
    RunningTask,
    RunningTasks,
    running_task_is_delivered_teardown,
    running_task_is_idle_after_result,
)
from ...scheduler import ThreadJob, ThreadScheduler
from ...transport import MessageRef, message_kind
from .. import arrival_order, first_start
from ..topics import _norm_thread, thread_filter_for, thread_scope_label
from ..types import TelegramCallbackQuery, TelegramIncomingMessage
from .reply import make_reply

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ..bridge import TelegramBridgeConfig

logger = get_logger(__name__)


# #525: rapid double/triple-tap of the inline Cancel button (or any path that
# can race onto the same progress message within a second) caused
# ``cancel.requested`` to fire three times for one user intent. Telegram
# delivered duplicate callbacks before the keyboard could be cleared; the
# downstream effect of repeat ``cancel_requested.set()`` is benign today, but
# the log noise + duplicate-dispatch hazard (any future side-effectful cancel
# action would inherit a 3x fan-out) warranted hardening.
#
# A 1-second TTL keyed on (chat_id, progress_message_id) is enough to dedupe
# the human-tap window without affecting legitimate retries seconds later
# (e.g. user types ``/cancel`` after the keyboard already dismissed).
_CANCEL_DEDUP_TTL_S = 1.0
_RECENT_CANCELS: dict[tuple[int, int], float] = {}


def _claim_cancel(chat_id: int, message_id: int) -> bool:
    """Return ``True`` if this cancel is the first fire within TTL, else
    ``False`` (caller should silently drop the duplicate). Side-effect: GCs
    expired entries.
    """
    now = time.monotonic()
    cutoff = now - _CANCEL_DEDUP_TTL_S
    # Best-effort GC: cheap because dict is keyed per active progress message.
    for k in [k for k, t in _RECENT_CANCELS.items() if t < cutoff]:
        _RECENT_CANCELS.pop(k, None)
    key = (chat_id, message_id)
    if key in _RECENT_CANCELS:
        return False
    _RECENT_CANCELS[key] = now
    return True


# #1738: answering a card shrinks its keyboard to the cancel button, which can
# land where Approve was, so the second of two quick taps cancelled the run.
# Any tap on an answer button counts, also one that turns out to answer nothing.
_TAP_GUARD_S = 2.0
_RECENT_TAPS: dict[tuple[int, int], float] = {}
JUST_TAPPED_TOAST = (
    "not cancelled: another button was just tapped. Tap cancel again to stop the run."
)


def note_card_tapped(chat_id: int, message_id: int) -> None:
    """Hold this card's cancel *button* (never a typed ``/cancel``) briefly.
    Side-effect: GCs expired entries."""
    now = time.monotonic()
    for k in [k for k, t in _RECENT_TAPS.items() if now - t >= _TAP_GUARD_S]:
        _RECENT_TAPS.pop(k, None)
    _RECENT_TAPS[(chat_id, message_id)] = now


def _just_tapped(chat_id: int, message_id: int) -> bool:
    tapped = _RECENT_TAPS.get((chat_id, message_id))
    return tapped is not None and time.monotonic() - tapped < _TAP_GUARD_S


def _drop_first_start_waiters(chat_id: int, task: RunningTask) -> int:
    """#1157: cancelling a run that hasn't reported its session yet also
    drops the messages waiting on it (they have no queued card to cancel
    from); each is told so. A run that has its session leaves its queued
    follow-ups to run, as before.

    #1164: the same goes for messages in its thread still in line behind an
    earlier one (no queued card yet either): dropped with a starting run,
    left to queue and run behind a run that has its session."""
    if task.resume is not None:
        return 0
    own = _norm_thread(task.thread_id)

    def same_thread(thread_id: int | None) -> bool:
        return _norm_thread(thread_id) == own

    return first_start.drop_waiting(
        chat_id, thread_filter=same_thread, command="cancel"
    ) + arrival_order.drop_waiting(chat_id, thread_filter=same_thread, command="cancel")


async def handle_cancel(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    running_tasks: RunningTasks,
    scheduler: ThreadScheduler | None = None,
    *,
    dropped_pending: bool = False,
) -> None:
    """``dropped_pending``: the #807 command barrier dropped a prompt sent
    just before this ``/cancel`` and already replied with its 🗑️ notice —
    that notice is this ``/cancel``'s reply, so a bare "nothing running"
    fallback is not sent as well (#1084). Every other reply still is."""
    reply = make_reply(cfg, msg)
    chat_id = msg.chat_id
    reply_id = msg.reply_to_message_id

    if reply_id is None:
        if msg.reply_to_text:
            await _reply_nothing_running(
                reply,
                "nothing is currently running for that message.",
                chat_id=chat_id,
                dropped_pending=dropped_pending,
            )
            return
        # Fallback: single active run or single queued job in this chat
        # #776: one entry per run — a live run is also registered under each
        # follow-up turn's message.
        from ...runner_bridge import unique_running_tasks

        # #826: in a forum (or private-chat topic) only the sender's own
        # thread is in scope — /cancel in topic B must never cancel topic A.
        tf = thread_filter_for(msg)
        matches = [
            (ref, t)
            for ref, t in unique_running_tasks(running_tasks)
            if ref.channel_id == chat_id and (tf is None or tf(t.thread_id))
        ]
        # #1176: a run whose final is out but whose process is still being
        # torn down is not running either. Finish the teardown and carry on to
        # the /at and /loop drops below, like the #902 idle case (not counted
        # as an idle session: it is no live session).
        delivered = [
            (ref, t) for ref, t in matches if running_task_is_delivered_teardown(t)
        ]
        if delivered:
            for _ref, task in delivered:
                task.cancel_requested.set()
            logger.info(
                "cancel.delivered_run_teardown",
                chat_id=chat_id,
                thread_id=msg.thread_id,
                progress_message_ids=[ref.message_id for ref, _t in delivered],
            )
            matches = [
                m for m in matches if not running_task_is_delivered_teardown(m[1])
            ]
        # #902: live sessions idling after their answer are not runs the user
        # can see. Close them, then carry on to the pending /at and /loop
        # cancel below (the /at confirmation says "Cancel with /cancel"), and
        # always reply. Any real work in scope keeps the behaviour below.
        idle_closed = 0
        if matches and all(running_task_is_idle_after_result(t) for _, t in matches):
            claimed = [
                (ref, t) for ref, t in matches if _claim_cancel(chat_id, ref.message_id)
            ]
            if not claimed:
                logger.debug(
                    "cancel.deduped",
                    chat_id=chat_id,
                    progress_message_id=matches[0][0].message_id,
                    source="text-fallback",
                )
                return
            for _ref, task in claimed:
                task.cancel_requested.set()
            idle_closed = len(claimed)
            logger.info(
                "cancel.idle_session_closed",
                chat_id=chat_id,
                thread_id=msg.thread_id,
                idle=idle_closed,
                progress_message_ids=[ref.message_id for ref, _t in claimed],
            )
            matches = []
        if len(matches) == 1:
            ref, task = matches[0]
            if not _claim_cancel(chat_id, ref.message_id):
                logger.debug(
                    "cancel.deduped",
                    chat_id=chat_id,
                    progress_message_id=ref.message_id,
                    source="text-fallback",
                )
                return
            logger.info(
                "cancel.requested",
                chat_id=chat_id,
                thread_id=msg.thread_id,
                progress_message_id=ref.message_id,
            )
            task.cancel_requested.set()
            _drop_first_start_waiters(chat_id, task)
            return
        if len(matches) > 1:
            logger.debug("cancel.ambiguous", chat_id=chat_id, active_runs=len(matches))
            await reply(
                text="multiple runs active — reply to the progress message to cancel a specific one."
            )
            return
        # Check queued jobs
        if scheduler is not None:
            queued = scheduler.queued_for_chat(chat_id, thread_filter=tf)
            if len(queued) == 1:
                job = await scheduler.cancel_queued(
                    chat_id, queued[0].progress_ref.message_id
                )
                if job:
                    await _edit_cancelled_message(cfg, queued[0].progress_ref, job)
                    return
            if len(queued) > 1:
                logger.debug(
                    "cancel.ambiguous", chat_id=chat_id, queued_jobs=len(queued)
                )
                await reply(
                    text="multiple jobs queued — reply to the progress message to cancel a specific one."
                )
                return
        # #1727: a prompt still on its way to the queue (sending its queued
        # card, say) is in neither list above; its card says it was dropped.
        if arrival_order.drop_waiting(
            chat_id, thread_filter=tf, command="cancel", in_flight=True
        ):
            return
        # Check pending /at delays for this chat (#288).
        from .. import at_scheduler

        pending_at = at_scheduler.cancel_pending_for_chat(chat_id, thread_filter=tf)
        # Check pending /loop entries for this chat (#289).  Also writes the
        # do-not-resume sentinel so the upstream session-scoped cron that
        # may still live in the JSONL transcript can never be re-fired by
        # us if the user later resumes the session manually.  #902: always
        # checked \u2014 a pending /at no longer hides the loops from /cancel.
        from ... import loop_scheduler

        pending_loops = loop_scheduler.cancel_pending_for_chat(
            chat_id, thread_filter=tf
        )
        dropped: list[str] = []
        if pending_at:
            dropped.append(
                f"{pending_at} pending /at run{'s' if pending_at != 1 else ''}"
            )
        if pending_loops:
            dropped.append(
                f"{pending_loops} active loop{'s' if pending_loops != 1 else ''}"
            )
        if dropped:
            # The idle-session close (#902) is incidental \u2014 not mentioned.
            await reply(text=f"\u274c cancelled {' and '.join(dropped)}.")
            return
        logger.debug(
            "cancel.nothing_running",
            chat_id=chat_id,
            thread_id=msg.thread_id,
            idle_closed=idle_closed,
        )
        if idle_closed:
            # #902: closing an idle session is news the 🗑️ notice doesn't
            # carry, so this reply is always sent.
            text = f"nothing running in this {thread_scope_label(msg)}"
            await reply(text=f"{text} \u2014 {_idle_closed_label(idle_closed)}.")
            return
        await _reply_nothing_running(
            reply,
            f"nothing running in this {thread_scope_label(msg)}.",
            chat_id=chat_id,
            dropped_pending=dropped_pending,
        )
        return

    progress_ref = MessageRef(channel_id=chat_id, message_id=reply_id)
    running_task = running_tasks.get(progress_ref)
    if running_task is None:
        if scheduler is not None:
            job = await scheduler.cancel_queued(chat_id, reply_id)
            if job is not None:
                logger.info(
                    "cancel.queued",
                    chat_id=chat_id,
                    progress_message_id=reply_id,
                    resume=job.resume_token.value,
                )
                await _edit_cancelled_message(cfg, progress_ref, job)
                return
        await _reply_nothing_running(
            reply,
            "nothing is currently running for that message.",
            chat_id=chat_id,
            dropped_pending=dropped_pending,
        )
        return

    if not _claim_cancel(chat_id, reply_id):
        logger.debug(
            "cancel.deduped",
            chat_id=chat_id,
            progress_message_id=reply_id,
            source="text-reply",
        )
        return
    if running_task_is_idle_after_result(running_task):
        # #902: the answer is already delivered — say what /cancel did.
        logger.info(
            "cancel.idle_session_closed",
            chat_id=chat_id,
            thread_id=msg.thread_id,
            idle=1,
            progress_message_ids=[reply_id],
        )
        running_task.cancel_requested.set()
        await reply(
            text=(
                "nothing is currently running for that message — "
                f"{_idle_closed_label(1)}."
            )
        )
        return
    logger.info(
        "cancel.requested",
        chat_id=chat_id,
        progress_message_id=reply_id,
    )
    running_task.cancel_requested.set()
    _drop_first_start_waiters(chat_id, running_task)


async def _reply_nothing_running(
    reply: Callable[..., Awaitable[object]],
    text: str,
    *,
    chat_id: int,
    dropped_pending: bool,
) -> None:
    """Send a "nothing running" reply unless the barrier's 🗑️ notice has
    already answered this ``/cancel`` (#1084)."""
    if dropped_pending:
        logger.debug("cancel.nothing_running.answered_by_drop", chat_id=chat_id)
        return
    await reply(text=text)


def _idle_closed_label(count: int) -> str:
    """#902: same wording as ``/new``'s idle close (#895)."""
    return "closed the idle sessions" if count > 1 else "closed the idle session"


async def handle_callback_cancel(
    cfg: TelegramBridgeConfig,
    query: TelegramCallbackQuery,
    running_tasks: RunningTasks,
    scheduler: ThreadScheduler | None = None,
) -> None:
    # Validate sender in group chats — prevent unauthorised users cancelling
    # another user's running task (#192).
    if (
        cfg.allowed_user_ids
        and query.sender_id is not None
        and query.sender_id not in cfg.allowed_user_ids
    ):
        logger.warning(
            "cancel.sender_not_allowed",
            chat_id=query.chat_id,
            sender_id=query.sender_id,
        )
        await cfg.bot.answer_callback_query(
            callback_query_id=query.callback_query_id,
            text="Not authorised",
        )
        return

    progress_ref = MessageRef(channel_id=query.chat_id, message_id=query.message_id)
    running_task = running_tasks.get(progress_ref)
    if running_task is None:
        if scheduler is not None:
            job = await scheduler.cancel_queued(query.chat_id, query.message_id)
            if job is not None:
                logger.info(
                    "cancel.queued",
                    chat_id=query.chat_id,
                    progress_message_id=query.message_id,
                    resume=job.resume_token.value,
                )
                await _edit_cancelled_message(cfg, progress_ref, job)
                await cfg.bot.answer_callback_query(
                    callback_query_id=query.callback_query_id,
                    text="dropped from queue.",
                )
                return
        if await _remove_unconfirmed_progress(cfg, query, progress_ref):
            return
        await cfg.bot.answer_callback_query(
            callback_query_id=query.callback_query_id,
            text="nothing is currently running for that message.",
        )
        return
    if _just_tapped(query.chat_id, query.message_id):
        logger.info(
            "cancel.ignored_after_tap",
            chat_id=query.chat_id,
            progress_message_id=query.message_id,
        )
        await cfg.bot.answer_callback_query(
            callback_query_id=query.callback_query_id,
            text=JUST_TAPPED_TOAST,
        )
        return
    if not _claim_cancel(query.chat_id, query.message_id):
        logger.debug(
            "cancel.deduped",
            chat_id=query.chat_id,
            progress_message_id=query.message_id,
            source="callback",
        )
        # Still ACK the callback to clear the user's spinner — Telegram
        # delivered an extra tap event; silently dropping the dedup'd
        # action while ACKing keeps the UX smooth.
        await cfg.bot.answer_callback_query(
            callback_query_id=query.callback_query_id,
            text="cancelling...",
        )
        return
    idle = running_task_is_idle_after_result(running_task)
    logger.info(
        "cancel.idle_session_closed" if idle else "cancel.requested",
        chat_id=query.chat_id,
        progress_message_id=query.message_id,
    )
    running_task.cancel_requested.set()
    _drop_first_start_waiters(query.chat_id, running_task)
    await cfg.bot.answer_callback_query(
        callback_query_id=query.callback_query_id,
        text=f"{_idle_closed_label(1)}." if idle else "cancelling...",
    )


async def _remove_unconfirmed_progress(
    cfg: TelegramBridgeConfig,
    query: TelegramCallbackQuery,
    progress_ref: MessageRef,
) -> bool:
    """#1029: remove the untracked copy of a progress message.

    A progress ``sendMessage`` that lost its response may still have been
    posted. Untether never learns that message's id, so it can't edit,
    finalise or delete it — until someone taps its cancel button, which is
    the one place the id arrives. No run owns the message, so nothing is
    cancelled: the copy is deleted and the toast says so.
    """
    claim = getattr(cfg.exec_cfg.transport, "claim_unconfirmed_progress", None)
    if not callable(claim):
        return False
    message = (query.raw or {}).get("message")
    date = message.get("date") if isinstance(message, dict) else None
    if not claim(query.chat_id, date):
        return False
    with message_kind("progress"):
        removed = await cfg.exec_cfg.transport.delete(ref=progress_ref)
    logger.info(
        "cancel.unconfirmed_progress_removed",
        chat_id=query.chat_id,
        progress_message_id=query.message_id,
        removed=removed,
    )
    await cfg.bot.answer_callback_query(
        callback_query_id=query.callback_query_id,
        text=(
            "out-of-date copy of a progress message — removed. "
            "Nothing was cancelled; use /cancel to stop a run."
            if removed
            else "out-of-date copy of a progress message — nothing was "
            "cancelled. Use /cancel to stop a run."
        ),
    )
    return True


async def _edit_cancelled_message(
    cfg: TelegramBridgeConfig,
    progress_ref: MessageRef,
    job: ThreadJob,
) -> None:
    tracker = ProgressTracker(engine=job.resume_token.engine)
    tracker.set_resume(job.resume_token)
    context_line = cfg.runtime.format_context_line(job.context)
    state = tracker.snapshot(context_line=context_line)
    message = cfg.exec_cfg.presenter.render_progress(
        state,
        elapsed_s=0.0,
        label="`cancelled`",
    )
    await cfg.exec_cfg.transport.edit(ref=progress_ref, message=message)
