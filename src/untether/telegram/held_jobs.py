"""Telegram side of a held queue (``scheduler.JobHold``): the queued card's
note and its **Run anyway** button."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, cast

import anyio

from ..antigravity import config_hold
from ..logging import get_logger
from ..progress import ProgressTracker
from ..scheduler import JobHold, ThreadJob, ThreadScheduler
from ..transport import MessageRef, RenderedMessage, SendOptions
from .budget_notice import EXPIRED_TOAST
from .context import queued_context_line

if TYPE_CHECKING:
    from ..live_followup import CwdFor
    from .bridge import TelegramBridgeConfig
    from .types import TelegramCallbackQuery

logger = get_logger(__name__)

RUN_HELD_CALLBACK_DATA = "untether:run_held"
RUN_HELD_TOAST = "Starting the held messages"


async def hold_for_job(job: ThreadJob, *, cwd_for: CwdFor) -> JobHold | None:
    if job.resume_token.engine != "antigravity" or not config_hold.pending():
        return None
    try:
        cwd = await cwd_for(job)
        if cwd is None:
            return None
        return await anyio.to_thread.run_sync(config_hold.hold_for, cwd)
    except Exception:  # noqa: BLE001 — the run reports a folder it can't use
        logger.warning("held_jobs.check_failed", chat_id=job.chat_id, exc_info=True)
        return None


async def show_held(
    cfg: TelegramBridgeConfig, job: ThreadJob, note: str
) -> MessageRef | None:
    from .bridge import CANCEL_MARKUP

    tracker = ProgressTracker(engine=job.resume_token.engine)
    tracker.set_resume(job.resume_token)
    chat_id = cast(int, job.chat_id)
    context_line = await queued_context_line(
        cfg.runtime,
        chat_id=chat_id,
        engine=job.resume_token.engine,
        context=job.context,
    )
    card = cfg.exec_cfg.presenter.render_progress(
        tracker.snapshot(context_line=context_line), elapsed_s=0.0, label="held"
    )
    run = {"text": "Run anyway", "callback_data": RUN_HELD_CALLBACK_DATA}
    message = RenderedMessage(
        text=f"{card.text}\n\n{note}",
        extra={
            **card.extra,
            "reply_markup": {
                "inline_keyboard": [[run], *CANCEL_MARKUP["inline_keyboard"]]
            },
        },
    )
    transport = cfg.exec_cfg.transport
    try:
        if job.progress_ref is not None:
            await transport.edit(ref=job.progress_ref, message=message)
            return None
        reply_to = MessageRef(channel_id=chat_id, message_id=job.user_msg_id)
        return await transport.send(
            channel_id=chat_id,
            message=message,
            options=SendOptions(
                reply_to=reply_to, notify=False, thread_id=job.thread_id
            ),
        )
    except Exception:  # noqa: BLE001 — a failed card must not stop the queue
        logger.warning("held_jobs.card_failed", chat_id=chat_id, exc_info=True)
        return None


async def handle_run_held(
    cfg: TelegramBridgeConfig,
    query: TelegramCallbackQuery,
    scheduler: ThreadScheduler,
) -> None:
    started = await scheduler.release_held(query.chat_id, query.message_id)
    logger.info(
        "held_jobs.run_anyway",
        chat_id=query.chat_id,
        message_id=query.message_id,
        sender_id=query.sender_id,
        started=started,
    )
    with contextlib.suppress(Exception):
        await cfg.bot.answer_callback_query(
            callback_query_id=query.callback_query_id,
            text=RUN_HELD_TOAST if started else EXPIRED_TOAST,
        )
