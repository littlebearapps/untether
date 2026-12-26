"""Telegram side of a held queue (``scheduler.JobHold``): the queued card's
note and its **Run anyway** button."""

from __future__ import annotations

import contextlib
import math
from typing import TYPE_CHECKING, cast

import anyio

from ..antigravity import config_hold
from ..config import ConfigError
from ..logging import get_logger
from ..progress import ProgressTracker
from ..scheduler import JobHold, ThreadJob, ThreadScheduler
from ..transport import MessageRef, RenderedMessage, SendOptions, Transport
from .budget_notice import EXPIRED_TOAST
from .context import queued_context_line
from .outbox import SUPERSEDED
from .render import render_markdown

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from ..live_followup import CwdFor
    from .bridge import TelegramBridgeConfig
    from .types import TelegramCallbackQuery

logger = get_logger(__name__)

# Then the ``JobHold.since`` the card shows.
RUN_HELD_CALLBACK_PREFIX = "untether:run_held:"
RUN_HELD_TOAST = "Starting the held messages"
# How long a message just taken off the queue may need to show its held card.
HELD_CARD_GRACE_S = 1.0


async def hold_for_job(job: ThreadJob, *, cwd_for: CwdFor) -> JobHold | None:
    if job.resume_token.engine != "antigravity" or not config_hold.pending():
        return None
    try:
        cwd = await cwd_for(job)
        if cwd is None:
            return None
        root = await anyio.to_thread.run_sync(config_hold.root_of, cwd)
    except ConfigError:
        return None  # no usable folder: the run refuses with the reason
    except Exception:  # noqa: BLE001 — can't rule a change out
        logger.warning("held_jobs.check_failed", chat_id=job.chat_id, exc_info=True)
        await config_hold.notice_settled(None)
        return config_hold.hold_unknown()
    await config_hold.notice_settled(root)
    return config_hold.hold_for(root, (job.chat_id, job.thread_id))


async def announce_changes(
    transport: Transport, roots: list[str], *, chat_id: int, thread_id: int | None
) -> None:
    """#1803: one message per project whose config a run changed without an
    answer to say so (a cancelled run)."""
    notices = [config_hold.notice_for(root, (chat_id, thread_id)) for root in roots]
    try:
        for note, settle in notices:
            text, entities = render_markdown(note)
            try:
                sent = await transport.send(
                    channel_id=chat_id,
                    message=RenderedMessage(text=text, extra={"entities": entities}),
                    options=SendOptions(notify=True, thread_id=thread_id),
                )
            except Exception:  # noqa: BLE001 — still owed: see ``config_hold``
                logger.debug("held_jobs.announce_failed", exc_info=True)
                sent = None
            logger.warning(
                "antigravity.config_change.announced", chat_id=chat_id, sent=bool(sent)
            )
            settle(sent is not None)
    finally:
        for _, settle in notices:
            settle(False)


async def announce_before_run(
    transport: Transport, cwd: Path | None, *, chat_id: int, thread_id: int | None
) -> None:
    """The same just before agy loads the change, for a run the queue doesn't
    hold: a trigger's, another chat's, or the first after ``/new``."""
    if cwd is None or not config_hold.owed():
        return
    root = await anyio.to_thread.run_sync(config_hold.root_of, cwd)
    await config_hold.notice_settled(root)
    if root in config_hold.unannounced():
        await announce_changes(transport, [root], chat_id=chat_id, thread_id=thread_id)


async def show_held(
    cfg: TelegramBridgeConfig,
    job: ThreadJob,
    hold: JobHold,
    waiting: Callable[[], bool],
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
    note, entities = render_markdown(hold.note)
    shift = len(f"{card.text}\n\n".encode("utf-16-le")) // 2
    run = {
        "text": "Run anyway",
        "callback_data": f"{RUN_HELD_CALLBACK_PREFIX}{hold.since!r}",
    }
    message = RenderedMessage(
        text=f"{card.text}\n\n{note}",
        extra={
            **card.extra,
            "entities": [
                *card.extra.get("entities", ()),
                *({**e, "offset": e["offset"] + shift} for e in entities),
            ],
            "reply_markup": {
                "inline_keyboard": [[run], *CANCEL_MARKUP["inline_keyboard"]]
            },
        },
    )
    transport = cfg.exec_cfg.transport
    if not waiting():
        return None  # dropped while this was built: its card is closed (#1803)
    try:
        if job.progress_ref is not None:
            edited = await transport.edit(ref=job.progress_ref, message=message)
            if edited is not None:
                # Not a card a newer edit pushed out, or a dropped message's.
                if waiting() and edited.raw is not SUPERSEDED:
                    hold.shown()
                return None
            if not waiting():
                return None
            # As plain text: nothing left that Telegram could reject.
            message = RenderedMessage(
                text=message.text,
                extra={"reply_markup": message.extra["reply_markup"]},
            )
        reply_to = MessageRef(channel_id=chat_id, message_id=job.user_msg_id)
        sent = await transport.send(
            channel_id=chat_id,
            message=message,
            options=SendOptions(
                reply_to=reply_to, notify=False, thread_id=job.thread_id
            ),
        )
        if sent is not None and not waiting():
            await transport.delete(ref=sent)  # dropped while it was sent
            return None
        if sent is not None:
            hold.shown()
        return sent
    except Exception:  # noqa: BLE001 — a failed card must not stop the queue
        logger.warning("held_jobs.card_failed", chat_id=chat_id, exc_info=True)
        return None


async def handle_run_held(
    cfg: TelegramBridgeConfig,
    query: TelegramCallbackQuery,
    scheduler: ThreadScheduler,
) -> None:
    since = math.nan  # covers no hold
    with contextlib.suppress(ValueError):
        since = float((query.data or "").removeprefix(RUN_HELD_CALLBACK_PREFIX))
    started = math.isfinite(since) and await scheduler.release_held(
        query.chat_id, query.message_id, since
    )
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
