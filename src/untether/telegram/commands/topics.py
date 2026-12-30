from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple, cast

from ...context import RunContext
from ...directives import DirectiveError
from ...logging import get_logger
from ...markdown import MarkdownParts
from ...runner_bridge import (
    RunningTasks,
    running_task_is_delivered_teardown,
    running_task_is_idle_after_result,
)
from ...scheduler import ThreadJob, ThreadScheduler
from ...transport import MessageRef, RenderedMessage, SendOptions
from ...transport_runtime import TransportRuntime
from ...utils.error_display import DIRECTIVE_NEXT_STEP, error_reply
from ..chat_prefs import ChatPrefsStore
from ..chat_sessions import ChatSessionStore
from ..context import (
    _format_context,
    _format_ctx_status,
    _merge_topic_context,
    _parse_project_branch_args,
    _usage_ctx_set,
    _usage_topic,
)
from ..files import split_command_args
from ..render import prepare_telegram
from ..topic_state import TopicStateStore
from ..topics import (
    ThreadFilter,
    _maybe_rename_topic,
    _topic_key,
    _topic_title,
    _topics_chat_project,
    _topics_command_error,
    thread_filter_for,
)
from ..types import TelegramIncomingMessage
from .overrides import require_settings_admin
from .reply import make_reply

if TYPE_CHECKING:
    from ..bridge import TelegramBridgeConfig

logger = get_logger(__name__)


class _CancelCounts(NamedTuple):
    """What ``/new`` cancelled: runs + queued follow-ups + pending loop
    entries, how many of those were idle post-result live sessions (#895),
    and the queued jobs it dropped, whose cards are still to close (#1717)."""

    cancelled: int
    idle: int = 0
    dropped: tuple[ThreadJob, ...] = ()

    @property
    def only_idle(self) -> bool:
        return self.cancelled > 0 and self.idle == self.cancelled


def _cancel_chat_tasks_counted(
    chat_id: int,
    running_tasks: RunningTasks | None,
    *,
    thread_filter: ThreadFilter | None = None,
    thread_id: int | None = None,
    scheduler: ThreadScheduler | None = None,
) -> _CancelCounts:
    """Cancel the running tasks for a chat (or one of its threads).

    Also drops any pending /loop entries for the chat (#289) so ``/new``
    cleanly resets loop state in addition to running runs.

    #826: ``thread_filter`` (from :func:`thread_filter_for`) limits both to
    the runs / loops of the sender's thread — ``/new`` in one forum topic
    never cancels another topic's work.  ``None`` = the whole chat.
    ``thread_id`` is the sender's thread, for the log only.

    #895: ``idle`` counts the cancelled runs that were live sessions idling
    after their answer (nothing in flight) — cancelling one only closes it.
    """
    cancelled = 0
    idle = 0
    delivered = 0
    skipped: set[int] = set()
    if running_tasks:
        for ref, task in running_tasks.items():
            if ref.channel_id != chat_id:
                continue
            stopping = task.cancel_requested.is_set()
            if thread_filter is not None and not thread_filter(task.thread_id):
                # #776: a live run sits under several refs — count it once.
                if not stopping:
                    skipped.add(id(task))
                continue
            # #1732: before the event wakes its canceller; after a /cancel too,
            # whose close would still let a written follow-up run.
            task.reset.set()
            if stopping:
                continue
            task.cancel_requested.set()
            if running_task_is_delivered_teardown(task):
                # #1372: its answer is out and only the process is exiting,
                # so the reply mustn't claim a cancel (#1176's /cancel rule).
                delivered += 1
                continue
            if running_task_is_idle_after_result(task):
                idle += 1
            cancelled += 1
    if cancelled or skipped or delivered:
        logger.info(
            "new.cancel_scope",
            chat_id=chat_id,
            thread_id=thread_id,
            scoped=thread_filter is not None,
            cancelled=cancelled,
            idle=idle,
            delivered_teardown=delivered,
            skipped_other_threads=len(skipped),
        )
    # #1157: messages waiting on a first run that hasn't reported its
    # session yet would otherwise start a fresh run once it is cancelled;
    # #1164: so would one still in line behind an earlier message.
    from .. import arrival_order, first_start

    first_start.drop_waiting(chat_id, thread_filter=thread_filter, command="new")
    arrival_order.drop_waiting(chat_id, thread_filter=thread_filter, command="new")
    # #1717: a queued follow-up would run on the old session once its run
    # stops, and save that session back.
    dropped = (
        scheduler.drop_for_new(
            chat_id, thread_filter=thread_filter, thread_id=thread_id
        )
        if scheduler is not None
        else []
    )
    if dropped:
        cancelled += len(dropped)
        logger.info(
            "new.queue_dropped",
            chat_id=chat_id,
            thread_id=thread_id,
            scoped=thread_filter is not None,
            dropped=len(dropped),
        )
    # #289: drop pending loop entries for the chat too.  Mirror the at
    # scheduler integration in handle_cancel — /new should leave no trace.
    from ... import loop_scheduler

    cancelled += loop_scheduler.cancel_pending_for_chat(
        chat_id, thread_filter=thread_filter
    )
    return _CancelCounts(cancelled=cancelled, idle=idle, dropped=tuple(dropped))


async def _close_dropped_card(
    cfg: TelegramBridgeConfig,
    *,
    chat_id: int,
    user_msg_id: int,
    thread_id: int | None,
    progress_ref: MessageRef | None,
    command: str = "new",
) -> None:
    """#1717: tell the sender ``/new`` (#1727: or ``/cancel``) dropped their
    message: on its queued card, or as a reply when it has none (or the edit
    fails)."""
    from ..first_start import dropped_notice

    message = RenderedMessage(text=dropped_notice(1, command=command))
    transport = cfg.exec_cfg.transport
    if (
        progress_ref is not None
        and await transport.edit(ref=progress_ref, message=message) is not None
    ):
        return
    await transport.send(
        channel_id=chat_id,
        message=message,
        options=SendOptions(
            reply_to=MessageRef(
                channel_id=chat_id, message_id=user_msg_id, thread_id=thread_id
            ),
            thread_id=thread_id,
        ),
    )


async def _close_dropped_cards(
    cfg: TelegramBridgeConfig, cancelled: _CancelCounts
) -> None:
    from .antigravity_plan import close_dropped_answer

    for job in cancelled.dropped:
        if job.answers is not None:
            await close_dropped_answer(cfg.exec_cfg.transport, job, "new")
            continue
        await _close_dropped_card(
            cfg,
            chat_id=cast(int, job.chat_id),
            user_msg_id=cast(int, job.user_msg_id),
            thread_id=cast("int | None", job.thread_id),
            progress_ref=job.progress_ref,
        )


def _cancel_chat_tasks(
    chat_id: int,
    running_tasks: RunningTasks | None,
    *,
    thread_filter: ThreadFilter | None = None,
    thread_id: int | None = None,
) -> int:
    """:func:`_cancel_chat_tasks_counted`, returning only the total."""
    return _cancel_chat_tasks_counted(
        chat_id, running_tasks, thread_filter=thread_filter, thread_id=thread_id
    ).cancelled


def _cancelled_label(counts: _CancelCounts) -> str | None:
    """#895: the ``/new`` reply's verb phrase for what it cancelled — None
    when nothing was. An idle post-result live session holds no run the user
    can see, so "cancelled run" would point at nothing; any in-flight work
    (a turn, background task, queued follow-up or loop) keeps it."""
    if not counts.cancelled:
        return None
    if counts.only_idle:
        return (
            "closed the idle sessions" if counts.idle > 1 else "closed the idle session"
        )
    return "cancelled run"


async def _handle_ctx_command(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    args_text: str,
    store: TopicStateStore,
    *,
    resolved_scope: str | None = None,
    scope_chat_ids: frozenset[int] | None = None,
) -> None:
    reply = make_reply(cfg, msg)
    error = _topics_command_error(
        cfg,
        msg.chat_id,
        resolved_scope=resolved_scope,
        scope_chat_ids=scope_chat_ids,
    )
    if error is not None:
        await reply(text=error)
        return
    chat_project = _topics_chat_project(cfg, msg.chat_id)
    tkey = _topic_key(msg, cfg, scope_chat_ids=scope_chat_ids)
    if tkey is None:
        await reply(text="this command only works inside a topic.")
        return
    tokens = split_command_args(args_text)
    action = tokens[0].lower() if tokens else "show"
    if action in {"show", ""}:
        snapshot = await store.get_thread(*tkey)
        bound = snapshot.context if snapshot is not None else None
        ambient = _merge_topic_context(chat_project=chat_project, bound=bound)
        try:
            resolved = cfg.runtime.resolve_message(
                text="",
                reply_text=msg.routing_reply_text,
                chat_id=msg.chat_id,
                ambient_context=ambient,
            )
        except DirectiveError as exc:
            await reply(text=error_reply(exc, DIRECTIVE_NEXT_STEP))
            return
        text = _format_ctx_status(
            cfg=cfg,
            runtime=cfg.runtime,
            bound=bound,
            resolved=resolved.context,
            context_source=resolved.context_source,
            snapshot=snapshot,
            chat_project=chat_project,
        )
        await reply(text=text)
        return
    # #1588: the binding applies to everyone's prompts in the topic.
    if action in {"set", "clear"} and not await require_settings_admin(cfg, msg):
        return
    if action == "set":
        rest = " ".join(tokens[1:])
        context, error = _parse_project_branch_args(
            rest,
            runtime=cfg.runtime,
            require_branch=False,
            chat_project=chat_project,
        )
        if error is not None:
            await reply(
                text=error_reply(
                    error,
                    _usage_ctx_set(chat_project=chat_project),
                    keep_paths=True,
                ),
            )
            return
        if context is None:
            await reply(
                text=f"\N{CROSS MARK} {_usage_ctx_set(chat_project=chat_project)}",
            )
            return
        if not await store.set_context(*tkey, context):
            await reply(
                text="this topic's project couldn't be saved; try again in a moment.",
            )
            return
        logger.info(
            "ctx.set",
            chat_id=tkey[0],
            thread_id=tkey[1],
            sender_id=msg.sender_id,
            scope="topic",
            project=context.project,
            branch=context.branch,
        )
        # Said before the rename, which waits for Telegram: the next /ctx set
        # starts from here, and would be confirmed first (#1935).
        await reply(
            text=f"topic bound to `{_format_context(cfg.runtime, context)}`",
        )
        await _maybe_rename_topic(
            cfg,
            store,
            chat_id=tkey[0],
            thread_id=tkey[1],
            context=context,
        )
        return
    if action == "clear":
        await store.clear_context(*tkey)
        logger.info(
            "ctx.cleared",
            chat_id=tkey[0],
            thread_id=tkey[1],
            sender_id=msg.sender_id,
            scope="topic",
        )
        await reply(text="topic binding cleared.")
        return
    await reply(
        text="unknown `/ctx` command. use `/ctx`, `/ctx set`, or `/ctx clear`.",
    )


def _parse_chat_ctx_args(
    args_text: str,
    *,
    runtime: TransportRuntime,
    default_project: str | None,
) -> tuple[RunContext | None, str | None]:
    tokens = split_command_args(args_text)
    if not tokens:
        return None, _usage_ctx_set(chat_project=None)
    if len(tokens) > 2:
        return None, "too many arguments"
    project_token: str | None = None
    branch: str | None = None
    first = tokens[0]
    if first.startswith("@"):
        branch = first[1:] or None
    else:
        project_token = first
        if len(tokens) == 2:
            second = tokens[1]
            if not second.startswith("@"):
                return None, "branch must be prefixed with @"
            branch = second[1:] or None
    project_key: str | None = None
    if project_token is None:
        if default_project is None:
            return None, "project is required"
        project_key = default_project
    else:
        project_key = runtime.normalize_project_key(project_token)
        if project_key is None:
            return None, f"unknown project {project_token!r}"
    return RunContext(project=project_key, branch=branch), None


async def _handle_chat_ctx_command(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    args_text: str,
    chat_prefs: ChatPrefsStore | None,
) -> None:
    reply = make_reply(cfg, msg)
    if chat_prefs is None:
        await reply(text="chat context unavailable; config path is not set.")
        return

    tokens = split_command_args(args_text)
    action = tokens[0].lower() if tokens else "show"
    if action in {"show", ""}:
        bound = await chat_prefs.get_context(msg.chat_id)
        try:
            resolved = cfg.runtime.resolve_message(
                text="",
                reply_text=msg.routing_reply_text,
                chat_id=msg.chat_id,
                ambient_context=bound,
            )
        except DirectiveError as exc:
            await reply(text=error_reply(exc, DIRECTIVE_NEXT_STEP))
            return
        source = resolved.context_source
        if bound is not None and resolved.context_source == "ambient":
            source = "bound"
        lines = [
            f"bound ctx: {_format_context(cfg.runtime, bound)}",
            f"resolved ctx: {_format_context(cfg.runtime, resolved.context)} (source: {source})",
        ]
        if bound is None:
            ctx_usage = (
                _usage_ctx_set(chat_project=None).removeprefix("usage: ").strip()
            )
            lines.append(f"note: no bound context — bind with {ctx_usage}")
        await reply(text="\n".join(lines))
        return
    # #1588: the binding applies to everyone's prompts in the chat.
    if action in {"set", "clear"} and not await require_settings_admin(cfg, msg):
        return
    if action == "set":
        rest = " ".join(tokens[1:])
        context, error = _parse_chat_ctx_args(
            rest,
            runtime=cfg.runtime,
            default_project=cfg.runtime.default_project,
        )
        if error is not None:
            await reply(
                text=error_reply(
                    error, _usage_ctx_set(chat_project=None), keep_paths=True
                ),
            )
            return
        if context is None:
            await reply(text=f"\N{CROSS MARK} {_usage_ctx_set(chat_project=None)}")
            return
        await chat_prefs.set_context(msg.chat_id, context)
        logger.info(
            "ctx.set",
            chat_id=msg.chat_id,
            thread_id=None,
            sender_id=msg.sender_id,
            scope="chat",
            project=context.project,
            branch=context.branch,
        )
        await reply(
            text=f"chat bound to `{_format_context(cfg.runtime, context)}`",
        )
        return
    if action == "clear":
        await chat_prefs.clear_context(msg.chat_id)
        logger.info(
            "ctx.cleared",
            chat_id=msg.chat_id,
            thread_id=None,
            sender_id=msg.sender_id,
            scope="chat",
        )
        await reply(text="chat context cleared.")
        return
    await reply(
        text="unknown `/ctx` command. use `/ctx`, `/ctx set`, or `/ctx clear`.",
    )


def _cancel_for_new(
    msg: TelegramIncomingMessage,
    running_tasks: RunningTasks | None,
    scheduler: ThreadScheduler | None = None,
) -> _CancelCounts:
    """``/new``'s cancel step, scoped to the sender's thread (#826)."""
    cancelled = _cancel_chat_tasks_counted(
        msg.chat_id,
        running_tasks,
        thread_filter=thread_filter_for(msg),
        thread_id=msg.thread_id,
        scheduler=scheduler,
    )
    if cancelled.cancelled:
        logger.info(
            "new.cancelled_running",
            chat_id=msg.chat_id,
            thread_id=msg.thread_id,
            count=cancelled.cancelled,
            idle=cancelled.idle,
        )
    return cancelled


def _supersede_plan_cards(msg: TelegramIncomingMessage) -> list[str]:
    """#1474: ``/new`` leaves no plan card that can still be approved (an
    Approve would resume the old thread). Same scope as ``/new``'s cancel."""
    from ...utils import antigravity_plan

    return antigravity_plan.supersede_chat(msg.chat_id, thread_filter_for(msg))


async def _retire_plan_cards(cfg: TelegramBridgeConfig, ids: list[str]) -> None:
    """Close the cards :func:`_supersede_plan_cards` superseded."""
    from ...runner import RETIRED_CARDS_KEY
    from ...runner_bridge import _retire_review_cards
    from ...utils import antigravity_plan

    if ids:
        retired = antigravity_plan.retire(ids, "closed")
        await _retire_review_cards(cfg.exec_cfg.transport, {RETIRED_CARDS_KEY: retired})


def _cleared_label(cancelled: _CancelCounts) -> str:
    label = _cancelled_label(cancelled)
    return f"{label} and cleared" if label else "cleared"


async def _handle_new_command(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    store: TopicStateStore,
    *,
    resolved_scope: str | None = None,
    scope_chat_ids: frozenset[int] | None = None,
    running_tasks: RunningTasks | None = None,
    scheduler: ThreadScheduler | None = None,
) -> None:
    reply = make_reply(cfg, msg)
    error = _topics_command_error(
        cfg,
        msg.chat_id,
        resolved_scope=resolved_scope,
        scope_chat_ids=scope_chat_ids,
    )
    if error is not None:
        await reply(text=error)
        return
    tkey = _topic_key(msg, cfg, scope_chat_ids=scope_chat_ids)
    if tkey is None:
        await reply(text="this command only works inside a topic.")
        return
    cancelled = _cancel_for_new(msg, running_tasks, scheduler)
    plan_cards = _supersede_plan_cards(msg)
    # #1717: before the card edits, which can wait seconds behind pacing.
    await store.clear_sessions(*tkey)
    await _close_dropped_cards(cfg, cancelled)
    await _retire_plan_cards(cfg, plan_cards)
    await reply(
        text=f"\N{BROOM} {_cleared_label(cancelled)} stored sessions for this topic."
    )


async def _handle_chat_new_command(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    store: ChatSessionStore,
    session_key: tuple[int, int | None] | None,
    running_tasks: RunningTasks | None = None,
    scheduler: ThreadScheduler | None = None,
) -> None:
    reply = make_reply(cfg, msg)
    cancelled = _cancel_for_new(msg, running_tasks, scheduler)
    plan_cards = _supersede_plan_cards(msg)
    # #1717: before the card edits, which can wait seconds behind pacing.
    if session_key is not None:
        await store.clear_sessions(session_key[0], session_key[1])
    await _close_dropped_cards(cfg, cancelled)
    await _retire_plan_cards(cfg, plan_cards)
    if session_key is None and not cancelled.cancelled:
        await reply(text="no stored sessions to clear for this chat.")
        return
    label = _cleared_label(cancelled)
    if msg.chat_type == "private":
        text = f"\N{BROOM} {label} stored sessions for this chat."
    else:
        text = f"\N{BROOM} {label} stored sessions for you in this chat."
    await reply(text=text)


async def _handle_topic_command(
    cfg: TelegramBridgeConfig,
    msg: TelegramIncomingMessage,
    args_text: str,
    store: TopicStateStore,
    *,
    resolved_scope: str | None = None,
    scope_chat_ids: frozenset[int] | None = None,
) -> None:
    reply = make_reply(cfg, msg)
    error = _topics_command_error(
        cfg,
        msg.chat_id,
        resolved_scope=resolved_scope,
        scope_chat_ids=scope_chat_ids,
    )
    if error is not None:
        await reply(text=error)
        return
    # #1588: creates a topic bound to a project (and maybe a new worktree).
    if not await require_settings_admin(cfg, msg):
        return
    chat_project = _topics_chat_project(cfg, msg.chat_id)
    context, error = _parse_project_branch_args(
        args_text,
        runtime=cfg.runtime,
        require_branch=True,
        chat_project=chat_project,
    )
    if error is not None or context is None:
        usage = _usage_topic(chat_project=chat_project)
        # #1439: the same shape as every other command's error reply.
        text = error_reply(error, usage, keep_paths=True) if error else usage
        await reply(text=text)
        return
    title = _topic_title(runtime=cfg.runtime, context=context)
    existing = await store.find_thread_for_context(msg.chat_id, context)
    stale_thread_id: int | None = None
    if existing is not None:
        updated = await cfg.bot.edit_forum_topic(
            chat_id=msg.chat_id,
            message_thread_id=existing,
            name=title,
        )
        if updated:
            await reply(
                text=f"topic already exists for {_format_context(cfg.runtime, context)} "
                "in this chat.",
            )
            return
        stale_thread_id = existing
    created = await cfg.bot.create_forum_topic(msg.chat_id, title)
    if created is None:
        await reply(text="failed to create topic.")
        return
    thread_id = created.message_thread_id
    if stale_thread_id is not None:
        await store.delete_thread(msg.chat_id, stale_thread_id)
    if not await store.set_context(
        msg.chat_id,
        thread_id,
        context,
        topic_title=title,
    ):
        await reply(
            text=f"created topic `{title}`, but its project couldn't be saved;"
            " try /ctx set in it in a moment.",
        )
        return
    logger.info(
        "topic.created",
        chat_id=msg.chat_id,
        thread_id=thread_id,
        sender_id=msg.sender_id,
        project=context.project,
        branch=context.branch,
    )
    await reply(text=f"created topic `{title}`.")
    bound_text = f"topic bound to `{_format_context(cfg.runtime, context)}`"
    rendered_text, entities = prepare_telegram(MarkdownParts(header=bound_text))
    await cfg.exec_cfg.transport.send(
        channel_id=msg.chat_id,
        message=RenderedMessage(text=rendered_text, extra={"entities": entities}),
        options=SendOptions(thread_id=thread_id),
    )
