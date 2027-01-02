from __future__ import annotations

import time
from typing import TYPE_CHECKING, cast

import anyio

from ... import loop_scheduler
from ...logging import get_logger
from ...markdown import HEADER_SEP, is_finished_message
from ...progress import ProgressTracker
from ...runner_bridge import (
    RunningTask,
    RunningTasks,
    note_card_cancelled,
    running_task_is_delivered_teardown,
    running_task_is_idle_after_result,
    task_behind_card,
)
from ...scheduler import ThreadJob, ThreadScheduler
from ...transport import MessageRef, message_kind
from .. import arrival_order, first_start
from ..bridge import send_plain
from ..context import queued_context_line
from ..tap_guard import just_tapped
from ..topics import _norm_thread, thread_filter_for, thread_scope_label
from ..types import TelegramCallbackQuery, TelegramIncomingMessage
from .reply import make_reply

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ...model import ResumeToken
    from ...utils.antigravity_plan import PendingPlan
    from ..bridge import TelegramBridgeConfig
    from ..topics import ThreadFilter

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


_ALREADY_STOPPING = "already stopping it."
# #1935: when a working run was last stopped, by chat and thread. Its process
# can be gone within 0.1 s; a second /cancel this soon is still for that run.
_SECOND_CANCEL_S = 2.0
_LAST_STOP: dict[tuple[int, object], float] = {}


def _just_stopped(chat_id: int, thread_filter: ThreadFilter | None) -> bool:
    since = time.monotonic() - _SECOND_CANCEL_S
    return any(
        chat == chat_id and at > since and (thread_filter is None or thread_filter(t))
        for (chat, t), at in _LAST_STOP.items()
    )


_PLANS_LABEL = "the approved plan before it started"
JUST_TAPPED_TOAST = (
    "not cancelled: another button was just tapped, or the buttons just changed."
    " Tap cancel again to stop the run."
)


def _cancelled_text(what: list[str]) -> str:
    return f"\u274c cancelled {' and '.join(what)}."


def _waiting(count: int) -> list[str]:
    """Messages dropped in line; each says so itself too."""
    if not count:
        return []
    return ["the message you just sent" if count == 1 else f"{count} waiting messages"]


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


async def _cancel_approved_plans(
    cfg: TelegramBridgeConfig,
    chat_id: int,
    match: Callable[[PendingPlan], bool],
    starting: str | None = None,
) -> int:
    """#1881: an approved plan (by a tap or by plan-auto) whose run hasn't
    started is nobody's running task or queued card, but it will change files.
    Withdraws the chat's that *match*."""
    from ...utils import antigravity_plan
    from .topics import _retire_plan_cards

    ids = antigravity_plan.cancel_approved(
        lambda plan: plan.channel_id == chat_id and match(plan), starting
    )
    if ids:
        logger.info("cancel.plan_withdrawn", chat_id=chat_id, request_ids=ids)
        await _retire_plan_cards(cfg, ids)
    return len(ids)


async def _cancel_plans_of(
    cfg: TelegramBridgeConfig, chat_id: int, task: RunningTask
) -> int:
    if task.resume is None:  # #1889: it may be about to carry one out
        starting = task.context.approved_plan if task.context else None
        return await _cancel_approved_plans(cfg, chat_id, lambda _: False, starting)
    session = task.resume.value
    return await _cancel_approved_plans(
        cfg, chat_id, lambda plan: plan.conversation_id == session
    )


# Beside another run, a typed /cancel is for that one.
_LOOP_GOES_ON = (
    "The loop goes on. To stop it, send /cancel (not as a reply) when no other "
    "run is working or waiting here."
)


def _job_token(task: RunningTask) -> str | None:
    """The loop whose job *task* is."""
    source = (task.context.trigger_source if task.context else None) or ""
    return source.removeprefix("loop:") if source.startswith("loop:") else None


def _loop_goes_on(chat_id: int, tf: ThreadFilter | None, task: RunningTask) -> bool:
    """#1934: once *task* is stopped, its loop starts another job. Also a
    session that paces itself: its next wake-up would start it again."""
    token = _job_token(task)
    session = task.resume.value if task.resume else None
    return any(
        entry.recurring and entry.iteration_count + 1 < entry.max_iterations
        if entry.token == token
        else entry.resume_token == session
        and (entry.kind == "wakeup" or entry.upstream_cron_id is not None)
        for entry in loop_scheduler.pending_for_chat(chat_id)
        if tf is None or tf(entry.thread_id)
    )


def _loops_label(count: int) -> list[str]:
    return [f"{count} active loop{'s' if count != 1 else ''}"] if count > 0 else []


def _drop_loops_of(
    chat_id: int, tf: ThreadFilter | None, stopped: list[RunningTask]
) -> list[str]:
    """#1934: a typed /cancel of a loop's job is for the loop too: drops the
    chat's (or topic's) loops, and returns what the reply says. A one-off job
    is no loop to the reader: its card says it was cancelled."""
    tokens = {token for task in stopped if (token := _job_token(task))}
    if not tokens and not any(_loop_goes_on(chat_id, tf, task) for task in stopped):
        return []
    one_off = sum(
        entry.token in tokens and not entry.recurring
        for entry in loop_scheduler.pending_for_chat(chat_id)
        if tf is None or tf(entry.thread_id)
    )
    count = loop_scheduler.cancel_pending_for_chat(chat_id, thread_filter=tf)
    return _loops_label(count - one_off)


async def _say_loop_goes_on(
    cfg: TelegramBridgeConfig, chat_id: int, reply_to: int, task: RunningTask
) -> None:
    # Unless a typed /cancel has stopped it in the meantime.
    if loop_scheduler.pending_for_chat(chat_id):
        await send_plain(
            cfg.exec_cfg.transport,
            chat_id=chat_id,
            user_msg_id=reply_to,
            thread_id=cast("int | None", task.thread_id),
            text=_LOOP_GOES_ON,
        )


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
        # #1746: Codex exec can still be going on with a goal, whose next turn
        # has no card yet, so the reply below is the only sign it was stopped.
        streams = [getattr(t.edits, "stream", None) for _ref, t in delivered]
        stopped = any(
            getattr(s, "starts_own_turns", False) and not s.stdout_eof for s in streams
        )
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
        # #1888: one that is stopping stays registered until its last message is
        # out, which can take long. This /cancel is for what still works.
        active = [m for m in matches if not m[1].cancel_requested.is_set()]
        if len(active) < len(matches) and all(
            running_task_is_idle_after_result(t) for _ref, t in active
        ):
            # #1887: a message still in line is what it's for, and says so; an
            # approved plan that waits for the stopping run is too.
            plans = await _cancel_approved_plans(
                cfg, chat_id, lambda plan: tf is None or tf(plan.thread_id)
            )
            waiting = arrival_order.drop_waiting(
                chat_id, thread_filter=tf, command="cancel", in_flight=True
            )
            loops = _drop_loops_of(
                chat_id, tf, [t for _ref, t in matches if t.cancel_requested.is_set()]
            )
            # #1922: so is an answer in the queue, whose card has no cancel button.
            answers = False
            if scheduler is not None:
                scheduler.drop_unwritten_answers(chat_id, thread_filter=tf)
            for queued_job in (
                scheduler.queued_for_chat(chat_id, thread_filter=tf)
                if scheduler is not None
                else ()
            ):
                card = queued_job.answers
                if card is not None and (
                    job := await scheduler.cancel_queued(chat_id, card.message_id)
                ):
                    await _edit_cancelled_message(cfg, card, job)
                    answers = True
            if plans or loops:
                told = [_PLANS_LABEL, *_waiting(waiting)] if plans else []
                await reply(text=_cancelled_text([*told, *loops]))
            elif not waiting and not answers:
                # #1877: not a double tap: a typed command always gets an answer.
                await reply(text=_ALREADY_STOPPING)
            return
        matches = active
        # #902: live sessions idling after their answer are not runs the user
        # can see. Close them, then carry on to the pending /at and /loop
        # cancel below (the /at confirmation says "Cancel with /cancel"), and
        # always reply. With real work in scope they are left alone and don't
        # count towards it (#1767).
        idle_closed = 0
        second = False
        working = [m for m in matches if not running_task_is_idle_after_result(m[1])]
        if working:
            matches = working
        elif matches and _just_stopped(chat_id, tf):
            second, matches = True, []  # for the run just stopped, not for these
        elif matches:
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
        if scheduler is not None and len(matches) < 2:
            scheduler.drop_unwritten_answers(chat_id, thread_filter=tf)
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
            _LAST_STOP[chat_id, task.thread_id] = time.monotonic()
            task.cancel_reply_due = True
            task.cancel_requested.set()
            loops = _drop_loops_of(chat_id, tf, [task])
            _drop_first_start_waiters(chat_id, task)
            await _cancel_plans_of(cfg, chat_id, task)
            if loops:
                await reply(text=_cancelled_text(loops))
            return
        if len(matches) > 1:
            logger.debug("cancel.ambiguous", chat_id=chat_id, active_runs=len(matches))
            await reply(
                text="multiple runs active — reply to the progress message to cancel a specific one."
            )
            return
        # #1881: nothing is running, so /cancel means the plan about to run.
        plans = await _cancel_approved_plans(
            cfg, chat_id, lambda plan: tf is None or tf(plan.thread_id)
        )
        own_card = False
        # Check queued jobs
        if scheduler is not None:
            queued = scheduler.queued_for_chat(chat_id, thread_filter=tf)
            if plans:  # that plan's own run, if it has a (held) card
                for own in [j for j in queued if j.context and j.context.approved_plan]:
                    queued.remove(own)
                    if job := await scheduler.cancel_queued(
                        chat_id, own.progress_ref.message_id
                    ):
                        await _edit_cancelled_message(cfg, own.progress_ref, job)
                        own_card = True
            if len(queued) == 1:
                card = queued[0].listed_as
                job = await scheduler.cancel_queued(chat_id, card.message_id)
                if job:
                    await _edit_cancelled_message(cfg, card, job)
                    if plans:
                        text = _cancelled_text([_PLANS_LABEL, "your queued message"])
                        await reply(text=text)
                    return
            if len(queued) > 1:
                logger.debug(
                    "cancel.ambiguous", chat_id=chat_id, queued_jobs=len(queued)
                )
                text = "multiple jobs queued — reply to the progress message to cancel a specific one."
                if plans:
                    text = f"{_cancelled_text([_PLANS_LABEL])} {text}"
                await reply(text=text)
                return
        # #1727: a prompt still on its way to the queue (sending its queued
        # card, say) is in neither list above; its card says it was dropped.
        waiting = arrival_order.drop_waiting(
            chat_id, thread_filter=tf, command="cancel", in_flight=True
        )
        if (waiting and not plans) or (own_card and not waiting):
            return  # the message, or the plan's card, says it
        # Check pending /at delays for this chat (#288).
        from .. import at_scheduler

        pending_at = at_scheduler.cancel_pending_for_chat(chat_id, thread_filter=tf)
        # Check pending /loop entries for this chat (#289).  Also writes the
        # do-not-resume sentinel so the upstream session-scoped cron that
        # may still live in the JSONL transcript can never be re-fired by
        # us if the user later resumes the session manually.  #902: always
        # checked \u2014 a pending /at no longer hides the loops from /cancel.
        pending_loops = loop_scheduler.cancel_pending_for_chat(
            chat_id, thread_filter=tf
        )
        dropped = [_PLANS_LABEL, *_waiting(waiting)] if plans else []
        if pending_at:
            dropped.append(
                f"{pending_at} pending /at run{'s' if pending_at != 1 else ''}"
            )
        dropped += _loops_label(pending_loops)
        if dropped:
            # The idle-session close (#902) is incidental \u2014 not mentioned.
            await reply(text=_cancelled_text(dropped))
            return
        logger.debug(
            "cancel.nothing_running",
            chat_id=chat_id,
            thread_id=msg.thread_id,
            idle_closed=idle_closed,
        )
        if second:
            await reply(text=_ALREADY_STOPPING)
            return
        if idle_closed:
            # #902: closing an idle session is news the 🗑️ notice doesn't
            # carry, so this reply is always sent.
            text = f"nothing running in this {thread_scope_label(msg)}"
            await reply(text=f"{text} \u2014 {_idle_closed_label(idle_closed)}.")
            return
        if stopped:
            await reply(
                text="stopped Codex. An answer it had already finished still arrives."
            )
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
        running_task = task_behind_card(running_tasks, progress_ref)
    if running_task is None:
        if scheduler is not None:  # #1922: an answer being written to its session
            scheduler.drop_if_unwritten(chat_id, reply_id)
        if await _cancel_approved_plans(
            cfg, chat_id, lambda plan: plan.extra.get("message_id") == reply_id
        ):
            await reply(text=f"❌ cancelled {_PLANS_LABEL}.")
            return
        if arrival_order.drop_answer(chat_id, reply_id):
            return  # #1922: the answer tapped there says it
        await _reply_nothing_running(
            reply,
            "nothing is currently running for that message.",
            chat_id=chat_id,
            dropped_pending=dropped_pending,
        )
        return

    if running_task.cancel_requested.is_set():
        await reply(text=_ALREADY_STOPPING)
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
        goes_on = _loop_goes_on(chat_id, None, running_task)
        running_task.cancel_requested.set()
        plans = await _cancel_plans_of(cfg, chat_id, running_task)
        await reply(
            text=f"❌ cancelled {_PLANS_LABEL}."
            if plans
            else "nothing is currently running for that message — "
            f"{_idle_closed_label(1)}."
        )
        if goes_on:
            await _say_loop_goes_on(cfg, chat_id, msg.message_id, running_task)
        return
    logger.info(
        "cancel.requested",
        chat_id=chat_id,
        progress_message_id=reply_id,
    )
    note_card_cancelled(running_task, progress_ref)
    if scheduler is not None:
        scheduler.drop_if_unwritten(progress_ref.channel_id, progress_ref.message_id)
    _LAST_STOP[chat_id, running_task.thread_id] = time.monotonic()
    running_task.cancel_reply_due = True
    goes_on = _loop_goes_on(chat_id, None, running_task)
    running_task.cancel_requested.set()
    _drop_first_start_waiters(chat_id, running_task)
    await _cancel_plans_of(cfg, chat_id, running_task)
    if goes_on:
        await _say_loop_goes_on(cfg, chat_id, msg.message_id, running_task)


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
        running_task = task_behind_card(running_tasks, progress_ref)
    if running_task is None:
        if await _remove_unconfirmed_progress(cfg, query, progress_ref):
            return
        await cfg.bot.answer_callback_query(
            callback_query_id=query.callback_query_id,
            text="nothing is currently running for that message.",
        )
        return
    if just_tapped(query.chat_id, query.message_id, arrived=query.received_at):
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
    note_card_cancelled(running_task, progress_ref)
    if scheduler is not None:
        scheduler.drop_if_unwritten(progress_ref.channel_id, progress_ref.message_id)
    goes_on = _loop_goes_on(query.chat_id, None, running_task)
    if not idle:
        _LAST_STOP[query.chat_id, running_task.thread_id] = time.monotonic()
    running_task.cancel_requested.set()
    _drop_first_start_waiters(query.chat_id, running_task)
    await _cancel_plans_of(cfg, query.chat_id, running_task)
    await cfg.bot.answer_callback_query(
        callback_query_id=query.callback_query_id,
        text=f"{_idle_closed_label(1)}." if idle else "cancelling...",
    )
    if goes_on:
        await _say_loop_goes_on(cfg, query.chat_id, query.message_id, running_task)


INTERRUPTED = "Interrupted by an Untether restart"  # a card left by a restart
# #1993: what ``pause_saved_goal`` is looking at: (chat, thread, over).
_GOAL_CHECKS: list[tuple[int, int | None, anyio.Event]] = []
_GOAL_UNCHECKED = (
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} Untether couldn't check whether Codex"
    " still has a goal here. If it has, it may go on after your next message; /new"
    " leaves it behind."
)


async def goal_checked(msg: TelegramIncomingMessage) -> None:
    """A ``/continue`` names no session, so it can't wait for its lock."""
    tf = thread_filter_for(msg)
    for chat_id, thread_id, over in [*_GOAL_CHECKS]:
        if chat_id == msg.chat_id and (tf is None or tf(thread_id)):
            await over.wait()


async def pause_saved_goal(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    running_tasks: RunningTasks,
    saved_session: Callable[[TelegramIncomingMessage], Awaitable[ResumeToken | None]],
    superseded: Callable[[], bool],
) -> None:
    """#1993: beside :func:`handle_cancel`, whose answer doesn't wait for it. A
    goal whose run is gone (a restart, a Codex that died) is still active in the
    chat's saved session, and the next message would set it going again."""
    check, notice = (msg.chat_id, msg.thread_id, anyio.Event()), None
    _GOAL_CHECKS.append(check)
    try:
        notice = await _pause_saved_goal(cfg, msg, running_tasks, saved_session)
    except Exception:  # noqa: BLE001 - it must not end the main loop
        logger.warning("cancel.saved_goal_failed", exc_info=True)
        notice = _GOAL_UNCHECKED
    finally:
        _GOAL_CHECKS.remove(check)
        check[2].set()
    if notice is not None and not superseded():  # after /new nobody goes on with it
        await make_reply(cfg, msg)(text=notice)


async def _pause_saved_goal(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    running_tasks: RunningTasks,
    saved_session: Callable[[TelegramIncomingMessage], Awaitable[ResumeToken | None]],
) -> str | None:
    saved = await saved_session(msg)
    if saved is None or saved.engine != "codex":
        return None
    from ...runners import codex_reads
    from ...runners.codex import CodexRunner

    runner = cfg.runtime.resolve_runner(resume_token=saved, engine_override=None).runner
    if not isinstance(runner, CodexRunner):
        return None
    # A reply is about that card only. With its resume line hidden, it still has
    # to be a card that this session can have left.
    card = msg.routing_reply_text or ""
    named = cfg.runtime.resolve_message(
        text="", reply_text=msg.routing_reply_text
    ).resume_token
    if (
        msg.reply_to_message_id is not None
        and named != saved
        and not (
            named is None
            and (
                INTERRUPTED in card
                or (
                    is_finished_message(card)
                    and card.split(HEADER_SEP, 2)[1] == saved.engine
                )
            )
        )
    ):
        return None
    tf = thread_filter_for(msg)
    lock = runner.lock_for(saved)
    # A run is at work on it (here or in another chat), or this /cancel is for
    # another one: each pauses its own goal.
    if lock.value == 0 or (
        named != saved
        and any(
            task.resume != saved
            for ref, task in running_tasks.items()
            if ref.channel_id == msg.chat_id and (tf is None or tf(task.thread_id))
        )
    ):
        return None
    async with lock:  # the chat's next message waits for it
        try:
            paused = await codex_reads.pause_goal(runner, saved.value)
        except Exception as exc:  # noqa: BLE001 - whatever it was, it's said
            kind = getattr(exc, "kind", type(exc).__name__)
            code = getattr(exc, "code", None)
            logger.warning(
                "cancel.saved_goal_unknown",
                chat_id=msg.chat_id,
                session_id=saved.value,
                error=kind,
                code=code,
            )
            # Too old for goals, or Codex's own answer: it knows no such thread,
            # or its goals are switched off.
            none = kind == "unsupported" or code in (-32600, -32601)
            return None if none else _GOAL_UNCHECKED
    logger.info(
        "cancel.saved_goal",
        chat_id=msg.chat_id,
        session_id=saved.value,
        paused=paused,
    )
    return None if paused is None else codex_reads.goal_notice(paused)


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
    if job.answers is not None:
        from .antigravity_plan import close_dropped_answer

        await close_dropped_answer(cfg.exec_cfg.transport, job, "cancel")
        return
    if job.context is not None and job.context.approved_plan:
        await _cancel_approved_plans(
            cfg, cast(int, job.chat_id), lambda _: False, job.context.approved_plan
        )
    tracker = ProgressTracker(engine=job.resume_token.engine)
    tracker.set_resume(job.resume_token)
    context_line = await queued_context_line(
        cfg.runtime,
        chat_id=job.chat_id,
        engine=job.resume_token.engine,
        context=job.context,
    )
    state = tracker.snapshot(context_line=context_line)
    message = cfg.exec_cfg.presenter.render_progress(
        state,
        elapsed_s=0.0,
        label="`cancelled`",
    )
    await cfg.exec_cfg.transport.edit(ref=progress_ref, message=message)
