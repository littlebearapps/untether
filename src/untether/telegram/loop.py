from __future__ import annotations

import contextlib
import itertools
import re
import shlex
import sys
import time
from collections import deque
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field, replace
from functools import partial
from operator import eq
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import anyio
from anyio.abc import TaskGroup

from .. import arrival_mode
from ..antigravity import config_hold
from ..commands import list_command_ids
from ..config import ConfigError
from ..config_watch import ConfigReload
from ..config_watch import watch_config as watch_config_changes
from ..context import (
    UNATTENDED_TRIGGER_PREFIXES,
    WEBHOOK_TRIGGER_PREFIX,
    RunContext,
    attended_context,
    unattended_trigger,
)
from ..directives import (
    DirectiveError,
    has_context_line,
    shows_context_footer,
    strip_context_lines,
)
from ..ids import RESERVED_CHAT_COMMANDS, RESERVED_COMMAND_IDS
from ..interactive.questions import note_answer_tap, tap_holding
from ..live_sessions import (
    live_backend,
    note_thread_scoped_chat,
    session_run_context,
    topic_filter,
)
from ..logging import get_logger
from ..markdown import is_finished_message, visible_controls
from ..model import EngineId, ResumeToken
from ..progress import ProgressTracker
from ..runners.run_options import (
    CLAUDE_PLAN_AUTO_MODE,
    PERMISSION_MODE_ALLOWS,
    EngineRunOptions,
    claude_tap_waits_for,
    held_mode,
    overrules_plan_auto,
    real_permission_mode,
    stricter_than,
)
from ..scheduler import FreshStart, ThreadJob, ThreadScheduler
from ..settings import TelegramTransportSettings
from ..transport import MessageRef, RenderedMessage, SendOptions, message_kind
from ..transport_runtime import ResolvedMessage
from ..utils.error_display import (
    DIRECTIVE_NEXT_STEP,
    error_reply,
    redact_marked_up_secrets,
)
from ..utils.paths import get_run_context
from . import arrival_order, first_start, held_jobs, settings_barrier
from .approval_originator import note_message_sender
from .bridge import CANCEL_CALLBACK_DATA, TelegramBridgeConfig, send_plain
from .budget_notice import handle_budget_run_callback, is_run_anyway_callback
from .chat_prefs import ChatPrefsStore, resolve_prefs_path, shared_prefs_store
from .chat_sessions import ChatSessionStore, resolve_sessions_path
from .client import poll_incoming
from .commands.cancel import (
    INTERRUPTED,
    goal_checked,
    handle_callback_cancel,
    handle_cancel,
    pause_saved_goal,
)
from .commands.file_transfer import FILE_PUT_USAGE, PROMPT_NOT_SENT
from .commands.handlers import (
    dispatch_callback,
    dispatch_command,
    get_reserved_commands,
    handle_agent_command,
    handle_chat_ctx_command,
    handle_chat_new_command,
    handle_ctx_command,
    handle_file_command,
    handle_file_put_default,
    handle_listen_command,
    handle_media_group,
    handle_model_command,
    handle_new_command,
    handle_reasoning_command,
    handle_topic_command,
    parse_callback_data,
    parse_slash_command,
    run_engine,
    save_file_put,
    set_command_menu,
    should_show_resume_line,
)
from .commands.parse import addressed_to_other_bot, is_cancel_command, parse_dot_typo
from .commands.reply import make_reply
from .commands.topics import _close_dropped_card
from .context import (
    _format_context,
    _merge_topic_context,
    _usage_ctx_set,
    _usage_topic,
    queued_context_line,
)
from .engine_defaults import resolve_engine_for_message
from .engine_overrides import drop_unsupported_reasoning, merge_overrides
from .first_start import dropped_notice
from .listen_mode import resolve_listen_mode, should_trigger_run
from .pending_finals import PendingFinals, resolve_pending_finals_path
from .reply_context import (
    append_reply_context,
    reply_is_from_self,
    strip_reply_routing_lines,
)
from .state_store import BEFORE_SLOTS, session_slot
from .steer import FOLLOWUP_COMMAND_IDS, maybe_steer, split_followup_command
from .tap_guard import (
    TAP_GUARD_S,
    asked_by,
    first_shown,
    message_about,
    note_notice,
)
from .topic_state import TopicStateStore, resolve_state_path
from .topics import (
    _maybe_update_topic_context,
    _resolve_topics_scope,
    _topic_key,
    _topics_chat_allowed,
    _topics_chat_project,
    _validate_topics_setup,
    thread_filter_for,
)
from .types import (
    TelegramCallbackQuery,
    TelegramIncomingMessage,
    TelegramIncomingUpdate,
)
from .voice import (
    check_voice_endpoint,
    resolve_transcription_prompt,
    transcribe_voice,
    voice_endpoint_keys_changed,
)

logger = get_logger(__name__)

__all__ = ["poll_updates", "run_main_loop", "send_with_resume"]

ForwardKey = tuple[int, int, int]
MessageKey = tuple[int, int]
_SEEN_MESSAGES_LIMIT = 2048
_SEEN_UPDATES_LIMIT = 4096

_handle_file_put_default = handle_file_put_default

# #528: AskUserQuestion text-reply echo. Earlier versions hard-sliced at
# [:100] which truncated mid-word with no ellipsis; the agent always
# received the full reply but the user couldn't see it in the chat.
_ANSWERED_ECHO_MAX = 300


# #965 D5: a reply to a secret question (Codex ``isSecret``) is never echoed.
_SECRET_ANSWER_ECHO = "Answer sent to Codex."


# #1818: a typed answer that arrives before the next question could be read.
_SAME_QUESTION_TEXT = (
    "More than one run asks that, so your answer wasn't sent. "
    "Tap Other on the one you mean, then type it."
)
_OTHER_QUESTION_TEXT = (
    "That message asks a different question, so your answer wasn't sent. "
    "The open one is: {}\nSend your answer to that."
)
_NEW_QUESTION_TEXT = "That's a new question: check it, then send your answer again."
_TAPPED_TEXT = "The answer you just tapped counts, so this message wasn't sent."


def _format_answered_echo(
    text: str, *, secret: bool = False, question: str | None = None
) -> str:
    """``question``: which one it answered, when several were open."""
    if len(text) > _ANSWERED_ECHO_MAX:
        text = f"{text[: _ANSWERED_ECHO_MAX - 1]}…"
    echo = _SECRET_ANSWER_ECHO if secret else f"↩️ Answered: {text}"
    return f"{echo}\nQuestion: {question}" if question else echo


async def _reply_about(
    reply: Callable[..., Awaitable[MessageRef | None]],
    chat_id: int,
    text: str,
    asks: tuple[str, int | None] | None,
) -> None:
    """Send *text*; ``asks``: the request and question it names, for a reply to
    it (#1817)."""
    ref = await reply(text=text)
    if asks is not None and ref is not None:
        note_notice(chat_id, cast(int, ref.message_id), *asks)


def _question_name(question: str) -> str:
    """A question for a chat line: one line, masked before the cut."""
    name = redact_marked_up_secrets(" ".join(visible_controls(question).split()))
    return name if len(name) <= 100 else f"{name[:99]}…"


def _chat_session_key(
    msg: TelegramIncomingMessage, *, store: ChatSessionStore | None
) -> tuple[int, int | None] | None:
    """Resolve the ``(chat_id, owner)`` key chat-mode sessions persist under.

    The second slot is a per-chat-type scope, not a single identity:

    * private chat, main thread — ``None`` (one session for the whole chat)
    * private chat, topic — the ``thread_id``, so each topic resumes
      independently (#734).  Telegram's private-chat topics carry a
      ``message_thread_id`` but are not forum topics, so ``TopicStateStore``
      never claims them; returning ``None`` here dropped their resume token
      entirely and every follow-up started a fresh agent session.
    * group / supergroup, topic — ``None``, because ``TopicStateStore`` owns
      forum topics (and wins on read, see ``ResumeResolver``)
    * group / supergroup, no topic — the ``sender_id``

    The slots can't collide: a chat is either private or a group, so a given
    ``chat_id`` only ever uses one of the thread-scoped and sender-scoped
    forms.
    """
    if store is None:
        return None
    if msg.chat_type == "private":
        return (msg.chat_id, msg.thread_id)
    if msg.thread_id is not None:
        return None
    if msg.sender_id is None:
        return None
    return (msg.chat_id, msg.sender_id)


async def _clear_failed_session(
    token: ResumeToken,
    *,
    topic_store: TopicStateStore | None,
    topic_key: tuple[int, int] | None,
    chat_session_store: ChatSessionStore | None,
    chat_session_key: tuple[int, int | None] | None,
) -> bool:
    """Clear the saved session a failed resume named; return whether one was
    removed (``on_resume_failed``).

    #1052: compare by session id, not just engine. A stale resume line names
    some other session, so its failure leaves the chat's (or topic's) own
    saved session alone, and the run says nothing was cleared.
    """
    cleared = False
    if topic_store is not None and topic_key is not None:
        cleared = await topic_store.clear_engine_session(
            topic_key[0],
            topic_key[1],
            token.engine,
            resume=token.value,
            context=get_run_context(),
        )
    if chat_session_store is not None and chat_session_key is not None:
        cleared = (
            await chat_session_store.clear_engine_session(
                chat_session_key[0],
                chat_session_key[1],
                token.engine,
                resume=token.value,
                context=get_run_context(),
            )
            or cleared
        )
    return cleared


async def _resolve_engine_run_options(
    chat_id: int,
    thread_id: int | None,
    engine: EngineId,
    chat_prefs: ChatPrefsStore | None,
    topic_store: TopicStateStore | None,
) -> EngineRunOptions | None:
    topic_override = None
    if topic_store is not None and thread_id is not None:
        topic_override = await topic_store.get_engine_override(
            chat_id, thread_id, engine
        )
    chat_override = None
    if chat_prefs is not None:
        chat_override = await chat_prefs.get_engine_override(chat_id, engine)
    merged = merge_overrides(topic_override, chat_override)
    if merged is None:
        return None
    # #416: sanitise a retired reasoning level HERE, the single producer of
    # per-chat options, so run_job, the live follow-up / steer comparisons and
    # the command resolver all see identical options (a stale level must never
    # fake an `options_changed`). The executor adds the user-facing note.
    return drop_unsupported_reasoning(
        engine,
        EngineRunOptions(
            model=merged.model,
            reasoning=merged.reasoning,
            permission_mode=merged.permission_mode,
            ask_questions=merged.ask_questions,
            diff_preview=merged.diff_preview,
            show_api_cost=merged.show_api_cost,
            show_subscription_usage=merged.show_subscription_usage,
            show_resume_line=merged.show_resume_line,
            show_info_line=merged.show_info_line,
            budget_enabled=merged.budget_enabled,
            budget_auto_cancel=merged.budget_auto_cancel,
            loop_enabled=merged.loop_enabled,
            web_search=merged.web_search,
        ),
    )


def _engine_runner(runtime: TransportRuntime, engine: EngineId) -> Any:
    with contextlib.suppress(Exception):  # the run reports a missing engine
        return runtime.resolve_runner(resume_token=None, engine_override=engine).runner
    return None


def _hold_to_arrival_mode(
    options: EngineRunOptions | None,
    *,
    chat_id: int,
    user_msg_id: int,
    engine: EngineId,
    context: RunContext | None,
    runtime: TransportRuntime,
) -> EngineRunOptions | None:
    """#1869: a message that waited never runs in a looser mode than the one it
    was sent in. Shared by ``run_job``, the live follow-up and the steer, and
    before ``_apply_trigger_overrides``: a trigger's mode, and the one a tapped
    Approve gives a plan's own run, still win."""
    arrivals = arrival_mode.arrival_modes(chat_id, user_msg_id, engine)
    if not arrivals or (
        context is not None
        and (context.permission_mode is not None or context.trigger_source is not None)
    ):
        return options
    runner = _engine_runner(runtime, engine)
    current = options.permission_mode if options is not None else None
    mode = current
    for arrival in arrivals:
        mode = held_mode(engine, arrival, mode, runner)
    held = mode != current
    why = (
        ", the mode it was sent in"
        if mode in arrivals
        else ": the permission mode was changed while it waited"
    )
    arrival_mode.set_note(
        chat_id,
        user_msg_id,
        f"Runs in {_mode_name(engine, mode)}{why}" if held else None,
    )
    if not held:
        return options
    base = options if options is not None else EngineRunOptions()
    wanted = replace(base, permission_mode=mode)
    # As the resolver gives it with nothing set: a live session compares them.
    return None if wanted == EngineRunOptions() else wanted


def is_plan_answer(context: RunContext | None) -> bool:
    """#1922: the answer to a question that an approved plan's run asked: only
    it has a mode of its own with neither a trigger nor a plan to carry out."""
    return (
        context is not None
        and context.permission_mode is not None
        and context.trigger_source is None
        and context.approved_plan is None
    )


def _unless_mode_changing(
    chat_id: int, options: EngineRunOptions | None
) -> EngineRunOptions | None:
    """#1915: for a message on its way into a running process. While the chat's
    mode is being changed they match none, so the message gets a run of its own,
    which waits for the change (``mode_at_start``)."""
    if not settings_barrier.mode_changing(chat_id):
        return options
    base = options if options is not None else EngineRunOptions()
    return replace(base, permission_mode=arrival_mode.UNKNOWN)


def _mode_name(engine: EngineId, mode: str | None) -> str:
    from ..runners.codex import CODEX_MODE_LABELS
    from .commands._antigravity_mode_text import antigravity_mode_label

    if engine == "codex":
        return CODEX_MODE_LABELS.get(mode or "auto", mode or "")
    if engine == "antigravity":
        return antigravity_mode_label(mode).capitalize()
    names = {"plan": "plan mode", CLAUDE_PLAN_AUTO_MODE: "plan mode (auto-approved)"}
    return names.get(mode or "", f"`{mode}`" if mode else "the engine's own mode")


# Trigger-level fields that win over the resolved chat/topic options for a
# trigger's own run (#330 permission_mode). Each is copied from RunContext.
_TRIGGER_OVERRIDE_FIELDS: tuple[str, ...] = (
    "permission_mode",
    "model",
    "reasoning",
    "allowed_tools",  # #1118
    "agent",  # #1121
    "max_turns",  # #1125
    "max_budget_usd",
    "max_elapsed_s",
)

# #1118: the mode a webhook with no own `permission_mode` runs in under
# `[triggers] webhook_defaults = "strict"`, instead of the chat's /planmode or
# engine config. Engines not listed are left alone. Codex `safe` is read-only
# on both transports (#421).
STRICT_WEBHOOK_DEFAULT_MODES: dict[str, str] = {
    "claude": "default",
    "codex": "safe",
    "antigravity": "workspace",
}


async def _refuse_strict_no_approval_webhook(
    cfg: TelegramBridgeConfig,
    chat_id: int,
    context: RunContext,
    engine_override: str | None,
) -> bool:
    """#1597: under strict webhook defaults, a webhook whose engine comes from
    the project (no ``engine`` of its own) and resolves to one without a safe
    mode (not in ``SAFE_MODE_WEBHOOK_ENGINES``) is refused before it is
    announced. One that names such an engine is skipped at config load unless
    it opts in.

    Fails closed, and never raises: the dispatcher's budget gate that calls
    this allows the run on any exception, so an engine that can't be resolved
    refuses, and a failed notice still refuses."""
    from ..triggers.settings import SAFE_MODE_WEBHOOK_ENGINES

    if not context.strict_webhook or engine_override is not None:
        return False
    try:
        engine = cfg.runtime.resolve_engine(engine_override=None, context=context)
    except Exception:  # noqa: BLE001 — refuse rather than run unchecked
        logger.warning(
            "trigger.webhook.engine_unresolved",
            trigger=context.trigger_source,
            exc_info=True,
        )
        engine = None
    if engine in SAFE_MODE_WEBHOOK_ENGINES:
        return False
    shown = engine or "an engine Untether couldn't resolve"
    logger.warning(
        "trigger.webhook.no_approval_engine_refused",
        trigger=context.trigger_source,
        engine=engine,
    )
    try:
        await cfg.exec_cfg.transport.send(
            channel_id=chat_id,
            message=RenderedMessage(
                text=(
                    f"\N{BLACK SQUARE FOR STOP} {context.trigger_source} not run: "
                    f"its project runs on {shown}, which has no safe mode for "
                    'webhooks, and [triggers] webhook_defaults = "strict" needs an '
                    "explicit opt-in. Set engine and "
                    "allow_unsafe_permission_mode = true on this webhook in "
                    "untether.toml to allow it."
                )
            ),
            options=SendOptions(notify=True),
        )
    except Exception:  # noqa: BLE001 — the refusal stands without its notice
        logger.warning(
            "trigger.webhook.no_approval_engine_notice_failed",
            trigger=context.trigger_source,
            exc_info=True,
        )
    return True


def _apply_trigger_overrides(
    run_options: EngineRunOptions | None,
    context: RunContext | None,
    *,
    engine: EngineId | None = None,
    log: bool = True,
) -> EngineRunOptions | None:
    """Apply a trigger's own overrides on top of resolved run_options (#330/#743).

    Dispatchers populate ``RunContext`` from the trigger config
    (``CronConfig.permission_mode``, …); each set field replaces the resolved
    per-chat/topic value for that run only. This is the single applier for
    every trigger-level option, used by ``run_job`` and by the live
    follow-up / steer comparisons so all three see identical options.

    ``log``: emit ``trigger.cron.<field>_override`` when an override changes
    the effective value. Only ``run_job`` logs; the comparison sites pass
    ``log=False`` so a follow-up or steer never prints a spurious override.
    """
    if context is None:
        return run_options
    fields = {
        name: value
        for name in _TRIGGER_OVERRIDE_FIELDS
        if (value := getattr(context, name, None)) is not None
    }
    derived: dict[str, object] = {}
    if context.strict_webhook and engine is not None:
        # #1118 strict: a webhook never runs mode-less (Claude's legacy `-p`
        # path) or in the chat's mode, and Claude pre-approves nothing
        # unless the webhook lists its own tools.
        strict_mode = STRICT_WEBHOOK_DEFAULT_MODES.get(engine)
        if strict_mode is not None and "permission_mode" not in fields:
            fields["permission_mode"] = strict_mode
            derived["strict_webhook_mode"] = True  # #1701
        if engine == "claude":
            fields.setdefault("allowed_tools", ())
    # #835: derived, not configured — the shared predicate marks cron and
    # webhook runs so the runner denies anything that would wait for a tap.
    # Never logged as an "override".
    if (source := unattended_trigger(context)) is not None:
        derived["unattended_trigger"] = source
    if "permission_mode" in fields:
        # #558 (08 §10, REVIEW M3): keep the trigger's own mode apart from
        # an inherited one, so the agy runner can refuse to inherit Full
        # access. Every other runner ignores the field.
        derived["trigger_permission_mode"] = fields["permission_mode"]
    if not fields and not derived:
        return run_options
    from dataclasses import replace

    base = run_options if run_options is not None else EngineRunOptions()
    if "reasoning" in fields:
        # #743: the cron's own level replaces the chat's, so a stale chat
        # level dropped by the resolver (#416) must not be reported as
        # ignored for this run.
        derived["ignored_reasoning"] = None
    new_options = replace(base, **fields, **derived)
    if engine is not None and "reasoning" in fields:
        # #416 parity with the resolver and the executor, so comparisons see
        # the same options the run is spawned with.
        new_options = drop_unsupported_reasoning(engine, new_options)
    if log:
        # A run Untether starts itself with a fixed mode (an approved
        # Antigravity plan, #981) carries no trigger; don't log it as a cron.
        source = context.trigger_source
        if source is None:
            prefix = "run"
        elif source.startswith(WEBHOOK_TRIGGER_PREFIX):
            prefix = "trigger.webhook"  # #1122; crons keep their names
        else:
            prefix = "trigger.cron"
        for name, value in fields.items():
            previous = getattr(run_options, name) if run_options is not None else None
            if previous != value:
                logger.info(
                    f"{prefix}.{name}_override",
                    trigger_source=context.trigger_source,
                    engine=engine,
                    **{f"chat_{name}": previous, f"trigger_{name}": value},
                )
    return new_options


def _trigger_restart_hint(source: object) -> str | None:
    """#1515: what a cron or webhook run killed by a restart says instead of
    "send your message again" — nobody is there to resend it. None for a
    human run (``/at`` and loop re-fires included: someone is in the chat).
    """
    if not isinstance(source, str) or not source.startswith(
        UNATTENDED_TRIGGER_PREFIXES
    ):
        return None
    trigger_id = source.partition(":")[2]
    if source.startswith(WEBHOOK_TRIGGER_PREFIX):
        return (
            f"Webhook run {trigger_id} was stopped by a restart and won't be retried."
        )
    # A run_once cron has no next slot, hence "a repeating schedule".
    return (
        f"Scheduled run {trigger_id} was stopped by a restart and won't be"
        " retried; a repeating schedule runs again at its next slot."
    )


# #751: (trigger_source, mode) pairs already warned about, per process.
_UNATTENDED_RISK_WARNED: set[tuple[str, str]] = set()
_UNATTENDED_RISK_WARNED_MAX = 256


def _note_unattended_approval_risk(
    context: RunContext | None,
    engine: EngineId | None,
    run_options: EngineRunOptions | None,
    engine_default_mode: Callable[[], str | None],
) -> None:
    """#751: warn once per (trigger, mode) when a cron or webhook run goes to
    Claude in a mode that asks for a Telegram tap nobody is there to give.

    Sees the real resolved mode — the cron's own, else the chat/topic
    preference, else engine config — which the config-time audit can't.
    Log only: since #835 those requests are denied at once (``outcome``).
    """
    if context is None or engine != "claude":
        return
    source = unattended_trigger(context)
    if source is None:
        return
    mode = run_options.permission_mode if run_options is not None else None
    if context.permission_mode is not None:
        # #1513: the trigger's own mode — a webhook's is not a cron's.
        origin = "webhook" if source.startswith(WEBHOOK_TRIGGER_PREFIX) else "cron"
    elif mode is not None:
        origin = "chat_pref"
    else:
        origin = "engine_config"
        try:
            mode = engine_default_mode()
        except Exception:  # noqa: BLE001 — a warning must never break a run
            return
    waits_for = claude_tap_waits_for(mode)
    if mode is None or waits_for is None:
        return
    key = (source, mode)
    if key in _UNATTENDED_RISK_WARNED:
        return
    if len(_UNATTENDED_RISK_WARNED) >= _UNATTENDED_RISK_WARNED_MAX:
        _UNATTENDED_RISK_WARNED.clear()
    _UNATTENDED_RISK_WARNED.add(key)
    logger.warning(
        "trigger.unattended_approval_risk",
        phase="dispatch",
        trigger=source,
        mode=mode,
        source=origin,
        waits_for=waits_for,
        # #835: nothing waits any more — such requests are denied at once.
        outcome="denied",
    )


def _allowed_chat_ids(cfg: TelegramBridgeConfig) -> set[int]:
    allowed = set(cfg.chat_ids or ())
    allowed.add(cfg.chat_id)
    allowed.update(cfg.runtime.project_chat_ids())
    allowed.update(cfg.allowed_user_ids)
    return allowed


async def _send_startup(cfg: TelegramBridgeConfig) -> None:
    from ..markdown import MarkdownParts
    from ..transport import RenderedMessage
    from .render import prepare_telegram

    logger.debug("startup.message", text=cfg.startup_msg)
    parts = MarkdownParts(header=cfg.startup_msg)
    text, entities = prepare_telegram(parts)
    message = RenderedMessage(text=text, extra={"entities": entities})
    sent = await cfg.exec_cfg.transport.send(
        channel_id=cfg.chat_id,
        message=message,
    )
    if sent is not None:
        logger.info("startup.sent", chat_id=cfg.chat_id)


def _reload_notice_targets(
    cfg: TelegramBridgeConfig,
    running_tasks: Mapping[MessageRef, object] | None,
    *,
    restart_pending: bool,
) -> list[tuple[int, int | None]]:
    """Who gets the reload notice, as ``(chat_id, thread_id)`` pairs (#1030).

    The reported diff only ever covers global keys, so no chat is "affected"
    by it. A hot-reload confirmation goes to the ``allowed_user_ids`` admin
    DMs (``cfg.chat_id`` when there are none) plus every chat with a run in
    flight: that keeps the "No restart needed" cue in front of the agent
    that made the edit (#547/#548) without posting in idle project chats.

    A pending restart affects every chat, so it keeps the #318 audience:
    every project chat plus the admin DMs, with ``cfg.chat_id`` only when
    neither exists (in project-routed deployments it is a placeholder).

    A busy chat is addressed in the thread (topic) its run started in, and
    that send stands in for the chat's plain one, so no chat is told twice.
    """
    from ..runner_bridge import running_task_is_live_idle

    chats: set[int] = set(cfg.allowed_user_ids or ())
    if restart_pending:
        chats.update(cfg.runtime.project_chat_ids())
    if not chats:
        chats.add(cfg.chat_id)
    targets: set[tuple[int, int | None]] = set()
    busy: set[int] = set()
    for ref, task in (running_tasks or {}).items():
        done = getattr(task, "done", None)
        if done is not None and done.is_set():
            continue
        # #776: a live session idling between turns has no run in flight.
        if running_task_is_live_idle(task):
            continue
        chat_id = cast(int, ref.channel_id)
        busy.add(chat_id)
        # #826: the task's thread, never the echoed ``ref.thread_id``.
        targets.add((chat_id, getattr(task, "thread_id", None)))
    targets.update((chat_id, None) for chat_id in chats - busy)
    return sorted(targets, key=lambda target: (target[0], target[1] or 0))


async def _notify_reload_applied(
    cfg: TelegramBridgeConfig,
    *,
    path: Path,
    hot_keys: list[str],
    restart_keys: list[str],
    restart_reasons: Sequence[str] = (),
    running_tasks: Mapping[MessageRef, object] | None = None,
) -> None:
    """#547 axis 2 / #548: send a reload confirmation so agents and users
    see "did my edit work?" answered in-chat (instead of having to switch to
    ``journalctl``). The headline framing ("No restart needed.") flips the
    trained-in agent reflex to ``systemctl restart`` after editing config.

    This is the only reload notice: a restart-only key is reported here too
    ("Restart required" / "Partial reload"), once per chat (#1030), and it
    pings. Recipients come from :func:`_reload_notice_targets`. Per-chat
    failures are logged and skipped — one bad chat can't mask the notice
    from the rest.

    ``restart_reasons`` (#1146) are restarts no edited key explains, e.g.
    triggers that failed at start-up.
    """
    restart_pending = bool(restart_keys) or bool(restart_reasons)
    if not hot_keys and not restart_pending:
        return
    from ..config_reload_notification import format_reload_notification

    text = format_reload_notification(
        path=path,
        hot_keys=hot_keys,
        restart_keys=restart_keys,
        restart_reasons=restart_reasons,
    )
    targets = _reload_notice_targets(
        cfg, running_tasks, restart_pending=restart_pending
    )
    sent_count = 0
    for chat_id, thread_id in targets:
        try:
            sent = await cfg.exec_cfg.transport.send(
                channel_id=chat_id,
                message=RenderedMessage(
                    text=text,
                    extra={"parse_mode": "Markdown"},
                ),
                # A pending restart needs action; a confirmation doesn't.
                options=SendOptions(notify=restart_pending, thread_id=thread_id),
            )
            if sent is not None:
                sent_count += 1
        except Exception as exc:  # noqa: BLE001 — logged then continue
            logger.warning(
                "config.reload.applied_notify.failed",
                chat_id=chat_id,
                thread_id=thread_id,
                error=str(exc),
            )
    logger.info(
        "config.reload.applied_notify.sent",
        hot_keys=hot_keys,
        restart_keys=restart_keys,
        restart_reasons=list(restart_reasons),
        targets=[list(target) for target in targets],
        sent_count=sent_count,
    )


async def _notify_trigger_cap(
    cfg: TelegramBridgeConfig, source: str, limit: int, timezone: str | None
) -> None:
    """#1568: a trigger reached its ``max_runs_per_day``. Silent, like the
    daily budget's skip notice."""
    from ..config_reload_notification import format_trigger_cap_notice

    await _notify_trigger_config_problem(
        cfg, format_trigger_cap_notice(source, limit, timezone), notify=False
    )


async def _notify_trigger_config_problem(
    cfg: TelegramBridgeConfig,
    text: str,
    *,
    notify: bool = True,
) -> None:
    """#1117: post a trigger config problem (skipped entries, or a whole
    ``[triggers]`` block that failed) to the admin DMs (#1248): the
    ``allowed_user_ids`` chats, or ``cfg.chat_id`` when there are none.
    Busy project chats are left out; only the hot-reload cue goes there.

    Rendered from markdown into entities (no parse mode), so validation text
    full of ``_`` can't make the send fail; the formatters escape user text
    (#1144), so a schedule's ``*`` shows as typed. Never raises.
    """
    from ..markdown import MarkdownParts
    from .render import prepare_telegram

    try:
        rendered, entities = prepare_telegram(MarkdownParts(header=text))
        targets = _reload_notice_targets(cfg, None, restart_pending=False)
    except Exception:  # noqa: BLE001 — a notice must never break startup/reload
        logger.warning("triggers.config_notice.crashed", exc_info=True)
        return
    sent_count = 0
    for chat_id, thread_id in targets:
        try:
            sent = await cfg.exec_cfg.transport.send(
                channel_id=chat_id,
                message=RenderedMessage(text=rendered, extra={"entities": entities}),
                options=SendOptions(notify=notify, thread_id=thread_id),
            )
            if sent is not None:
                sent_count += 1
        except Exception as exc:  # noqa: BLE001 — logged then continue
            logger.warning(
                "triggers.config_notice.failed",
                chat_id=chat_id,
                thread_id=thread_id,
                error=str(exc),
            )
    logger.info(
        "triggers.config_notice.sent",
        targets=[list(target) for target in targets],
        sent_count=sent_count,
    )


def format_state_quarantined_notice(path: Path, backup: Path) -> str:
    """#1381: admin notice for a state file moved aside by #1277."""
    restore = f"mv {shlex.quote(str(backup))} {shlex.quote(str(path))}"
    return (
        "⚠️ **Saved settings were reset**\n\n"
        f"Untether couldn't read `{path.name}` (damaged, or written by a newer"
        " Untether version), so it moved the file aside and started fresh."
        " Every setting saved in it is back to its default until you restore it."
        " For chat settings that includes each chat's **permission mode**,"
        " engine and `/ctx` binding.\n\n"
        f"Backup: `{backup}`\n"
        f"Restore: `{restore}`\n"
        "If a newer Untether wrote it, upgrade before restoring."
    )


async def _notify_new_invalid_triggers(
    cfg: TelegramBridgeConfig,
    state: TelegramLoopState,
    invalid: Sequence[InvalidTrigger],
    *,
    trigger_manager: TriggerManager | None,
    exposed: bool,
) -> None:
    """#1117: on reload, announce only entries not already announced (an
    unrelated edit doesn't repeat the notice; a fixed entry is forgotten).

    #1146: ``auth="none"`` webhooks the reload refused are announced the same
    way, and the notice only says "reloaded normally" when the triggers (and
    the webhook server) are really running."""
    from ..config_reload_notification import format_invalid_triggers_notice

    refused = trigger_manager.refused_webhook_ids if trigger_manager else ()
    new = [item for item in invalid if item not in state.trigger_invalid_notified]
    new_refused = [i for i in refused if i not in state.trigger_refused_notified]
    state.trigger_invalid_notified = set(invalid)
    state.trigger_refused_notified = set(refused)
    if new or new_refused:
        await _notify_trigger_config_problem(
            cfg,
            format_invalid_triggers_notice(
                new,
                phase="reload",
                refused_webhook_ids=new_refused,
                exposed=exposed,
                running=trigger_manager is not None,
                webhook_server_running=not state.webhook_server_refused,
            ),
        )


async def _warn_config_permissions(
    cfg: TelegramBridgeConfig,
    state: TelegramLoopState,
    config_path: Path | None,
) -> None:
    """#1219: warn (log + one Telegram notice) when the config holds an
    inline secret and other local users can read it or its directory, a
    backup is readable, or (#1595) the state files or their directory are.
    Untether's own state files are tightened first (#1710).
    Only when a finding is new. Never raises."""
    if config_path is None:
        return
    from ..config import config_permission_fixes, read_config, tighten_state_files

    try:
        tighten_state_files(config_path.parent)
        fixes = config_permission_fixes(
            config_path, read_config(config_path, log_toml_errors=False)
        )
    except Exception:  # noqa: BLE001 — a permission check must never break a load
        logger.debug("config.file_permissions.check_failed", exc_info=True)
        return
    previous = state.config_permission_fixes
    state.config_permission_fixes = tuple(fixes)
    # Only a new finding warns; a partial fix just updates the state.
    if not set(fixes) - set(previous):
        return
    logger.warning(
        "config.file_permissions",
        path=str(config_path),
        fixes=list(fixes),
        found=list(fixes.values()),
        hint=(
            "Other local users may be able to read what `found` lists; run "
            "the chmod commands, or move secrets to the environment (see "
            "docs/reference/env-vars.md)."
        ),
    )
    from ..config_reload_notification import format_config_permissions_notice

    await _notify_trigger_config_problem(cfg, format_config_permissions_notice(fixes))


_ROLE_ID_KEYS = ("admin_user_ids", "approver_user_ids")


async def _warn_role_ids_outside_allowlist(cfg: TelegramBridgeConfig) -> None:
    """#1589 / #1133: a listed id that isn't in ``allowed_user_ids`` is dropped
    before any role check, so a typo silently locks everyone out of those
    actions. Warn (log + admin-DM notice). Quiet for an open bot."""
    allowed = set(cfg.allowed_user_ids)
    if not allowed:
        return
    missing = {
        key: sorted(set(getattr(cfg, key)) - allowed)
        for key in _ROLE_ID_KEYS
        if set(getattr(cfg, key)) - allowed
    }
    if not missing:
        return
    logger.warning("config.role_ids_not_allowed", **missing)
    lines = "\n".join(
        f"- `{key}`: {', '.join(str(i) for i in ids)}" for key, ids in missing.items()
    )
    await _notify_trigger_config_problem(
        cfg,
        "⚠️ These ids aren't in `allowed_user_ids`, so Untether ignores them "
        f"before checking any role:\n{lines}\nAdd them there or fix the id.",
    )


async def _notify_strict_webhook_changes(
    cfg: TelegramBridgeConfig,
    changes: Sequence[StrictWebhookChange],
) -> None:
    """#1118: one notice listing the newly found compat-mode webhooks that
    ``webhook_defaults = "strict"`` would change. Nothing when none are new."""
    if not changes:
        return
    from ..config_reload_notification import format_strict_webhook_changes_notice

    await _notify_trigger_config_problem(
        cfg, format_strict_webhook_changes_notice(changes)
    )


def _allowed_tools_tuple(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return tuple(part.strip() for part in value.split(",") if part.strip())
    if isinstance(value, (list, tuple)):
        return tuple(str(item).strip() for item in value if item is not None)
    return ()


async def _audit_trigger_permissions(
    cfg: TelegramBridgeConfig,
    state: TelegramLoopState,
    settings: TriggersSettings,
    *,
    reason: str,
) -> None:
    """#1142: warn (once per finding) about crons that inherit a bypass mode
    and risky ``agent_run`` webhooks. Reads each trigger chat's ``/planmode``
    the way ``run_job`` does. Never raises: an audit must not stop triggers."""
    from ..permission_audit import (
        ANTIGRAVITY_ENGINE,
        CLAUDE_ENGINE,
        TriggerEngineDefaults,
        audit_trigger_permission_risks,
        log_trigger_permission_risks,
        trigger_chat_engine_pairs,
    )

    try:
        runtime = cfg.runtime

        def resolve(engine: str | None, project: str | None) -> str:
            return runtime.resolve_engine(
                engine_override=engine, context=RunContext(project=project)
            )

        def runner_attr(engine: str, name: str) -> object:
            if engine not in runtime.engine_ids:
                return None
            runner = runtime.resolve_runner(
                resume_token=None, engine_override=engine
            ).runner
            return getattr(runner, name, None)

        modes: dict[tuple[int, str], str | None] = {}
        if state.chat_prefs is not None:
            for chat_id, engine in trigger_chat_engine_pairs(
                settings, default_chat_id=cfg.chat_id, resolve_engine=resolve
            ):
                override = await state.chat_prefs.get_engine_override(chat_id, engine)
                modes[(chat_id, engine)] = (
                    override.permission_mode if override is not None else None
                )
        spent: set[str] = set()
        if runtime.config_path is not None and any(
            cron.run_once for cron in settings.crons
        ):
            from ..triggers import run_once_state

            spent = set(
                run_once_state.load_fired_state(
                    run_once_state.resolve_state_path(runtime.config_path)
                )
            )
        claude_mode = runner_attr(CLAUDE_ENGINE, "permission_mode")
        agy_mode = runner_attr(ANTIGRAVITY_ENGINE, "default_permission_mode")
        defaults = TriggerEngineDefaults(
            claude_mode=claude_mode if isinstance(claude_mode, str) else None,
            claude_skip_permissions=runner_attr(
                CLAUDE_ENGINE, "dangerously_skip_permissions"
            )
            is True,
            claude_allowed_tools=_allowed_tools_tuple(
                runner_attr(CLAUDE_ENGINE, "allowed_tools")
            ),
            claude_allowed_tools_explicit=runner_attr(
                CLAUDE_ENGINE, "allowed_tools_explicit"
            )
            is True,
            antigravity_mode=agy_mode if isinstance(agy_mode, str) else None,
        )
        risks = audit_trigger_permission_risks(
            settings,
            default_chat_id=cfg.chat_id,
            resolve_engine=resolve,
            defaults=defaults,
            chat_mode=lambda chat_id, engine: modes.get((chat_id, engine)),
            spent_cron_ids=spent,
        )
        log_trigger_permission_risks(
            risks, warned=state.trigger_permission_risks_warned, reason=reason
        )
    except Exception:  # noqa: BLE001 — a warning must never break triggers
        logger.warning("trigger.permission_audit.failed", exc_info=True)


async def _notify_trigger_block_failure_on_reload(
    cfg: TelegramBridgeConfig,
    state: TelegramLoopState,
    trigger_manager: TriggerManager | None,
    error: str,
) -> None:
    """#1117: a reload whose ``[triggers]`` block failed keeps the previous
    triggers, so say so in Telegram, naming the webhooks whose old secret is
    still accepted. Once per distinct error.

    #1146: if start-up refused the webhook server, only the crons are still
    running and no webhook secret is being accepted."""
    from ..config_reload_notification import format_trigger_block_failure_notice

    if state.trigger_block_error_notified == error:
        return
    state.trigger_block_error_notified = error
    active = trigger_manager.secret_webhook_ids() if trigger_manager else []
    await _notify_trigger_config_problem(
        cfg,
        format_trigger_block_failure_notice(
            error,
            phase="reload",
            running=trigger_manager is not None,
            active_secret_webhook_ids=active,
            webhook_server_running=not state.webhook_server_refused,
        ),
    )


def _dispatch_builtin_command(
    *,
    ctx: TelegramCommandContext,
    command_id: str,
) -> bool:
    cfg = ctx.cfg
    msg = ctx.msg
    args_text = ctx.args_text
    topic_store = ctx.topic_store
    chat_prefs = ctx.chat_prefs
    resolved_scope = ctx.resolved_scope
    scope_chat_ids = ctx.scope_chat_ids
    reply = ctx.reply
    task_group = ctx.task_group
    if command_id in settings_barrier.SETTINGS_COMMANDS:
        # #1265: later prompts in this chat wait for the change to land;
        # #1539: and it waits for the settings commands sent before it.
        task_group = settings_barrier.Guarded(
            task_group, msg.chat_id, msg.message_id, wait=True, command=command_id
        )

    async def in_context(run: Callable[..., Awaitable[None]]) -> None:
        context = ctx.ambient_context
        if ctx.settled_context is not None:
            refused, context = await ctx.settled_context()
            if refused:
                return
        await run(ambient_context=context)

    if command_id == "file":
        if not cfg.files.enabled:
            handler = partial(
                reply,
                text="file transfer disabled; enable `[transports.telegram.files]`.",
            )
        else:
            handler = partial(
                in_context,
                partial(
                    handle_file_command, cfg, msg, args_text, topic_store=topic_store
                ),
            )
        task_group.start_soon(handler)
        return True

    if command_id == "ctx":
        topic_key = (
            _topic_key(msg, cfg, scope_chat_ids=scope_chat_ids)
            if cfg.topics.enabled and topic_store is not None
            else None
        )
        if topic_key is not None:
            handler = partial(
                handle_ctx_command,
                cfg,
                msg,
                args_text,
                topic_store,
                resolved_scope=resolved_scope,
                scope_chat_ids=scope_chat_ids,
            )
        else:
            handler = partial(
                handle_chat_ctx_command,
                cfg,
                msg,
                args_text,
                chat_prefs,
            )
        task_group.start_soon(handler)
        return True

    if command_id == "new":
        topic_key = (
            _topic_key(msg, cfg, scope_chat_ids=scope_chat_ids)
            if cfg.topics.enabled and topic_store is not None
            else None
        )
        if topic_key is not None:
            handler: Callable[..., Awaitable[None]] = partial(
                handle_new_command,
                cfg,
                msg,
                topic_store,
                resolved_scope=resolved_scope,
                scope_chat_ids=scope_chat_ids,
                running_tasks=ctx.running_tasks,
                scheduler=ctx.scheduler,
            )
        elif ctx.chat_session_store is not None:
            handler = partial(
                handle_chat_new_command,
                cfg,
                msg,
                ctx.chat_session_store,
                ctx.chat_session_key,
                running_tasks=ctx.running_tasks,
                scheduler=ctx.scheduler,
            )
        else:
            # Stateless mode: just cancel running tasks and reply
            async def _stateless_new() -> None:
                from .commands.topics import (
                    _cancel_chat_tasks_counted,
                    _cancelled_label,
                    _close_dropped_cards,
                    _retire_plan_cards,
                    _supersede_plan_cards,
                )

                # #826: a forum topic's /new only cancels that topic's runs.
                cancelled = _cancel_chat_tasks_counted(
                    msg.chat_id,
                    ctx.running_tasks,
                    thread_filter=thread_filter_for(msg),
                    thread_id=msg.thread_id,
                    scheduler=ctx.scheduler,
                )
                plan_cards = _supersede_plan_cards(msg)  # #1474
                await _close_dropped_cards(cfg, cancelled)
                await _retire_plan_cards(cfg, plan_cards)
                # #895: an idle post-result live session is "closed", not a run.
                label = _cancelled_label(cancelled) or "no stored sessions to clear"
                await reply(text=f"{label} for this chat.")

            handler = _stateless_new
        task_group.start_soon(handler)
        return True

    if cfg.topics.enabled and topic_store is not None:
        if command_id == "topic":
            handler = partial(
                handle_topic_command,
                cfg,
                msg,
                args_text,
                topic_store,
                resolved_scope=resolved_scope,
                scope_chat_ids=scope_chat_ids,
            )
        else:
            handler = None
        if handler is not None:
            task_group.start_soon(handler)
            return True

    if command_id == "model":
        handler = partial(
            in_context,
            partial(
                handle_model_command,
                cfg,
                msg,
                args_text,
                topic_store=topic_store,
                chat_prefs=chat_prefs,
                resolved_scope=resolved_scope,
                scope_chat_ids=scope_chat_ids,
            ),
        )
        task_group.start_soon(handler)
        return True

    if command_id == "agent":
        handler = partial(
            in_context,
            partial(
                handle_agent_command,
                cfg,
                msg,
                args_text,
                topic_store=topic_store,
                chat_prefs=chat_prefs,
                resolved_scope=resolved_scope,
                scope_chat_ids=scope_chat_ids,
            ),
        )
        task_group.start_soon(handler)
        return True

    if command_id == "reasoning":
        handler = partial(
            in_context,
            partial(
                handle_reasoning_command,
                cfg,
                msg,
                args_text,
                topic_store=topic_store,
                chat_prefs=chat_prefs,
                resolved_scope=resolved_scope,
                scope_chat_ids=scope_chat_ids,
            ),
        )
        task_group.start_soon(handler)
        return True

    if command_id in FOLLOWUP_COMMAND_IDS and not args_text.strip():
        # #775: bare /steer or /queue sets the default (the `<text>` form is
        # split off in route_message and runs as a prompt).
        from .commands.followup import handle_followup_default_command

        handler = partial(
            in_context,
            partial(
                handle_followup_default_command,
                cfg,
                msg,
                command_id,
                topic_store=topic_store,
                chat_prefs=chat_prefs,
                scope_chat_ids=scope_chat_ids,
            ),
        )
        task_group.start_soon(handler)
        return True

    if command_id in {"listen", "trigger"}:
        # #297: /trigger is a deprecated alias for /listen. The handler
        # prepends a deprecation notice when invoked_as="trigger".
        handler = partial(
            handle_listen_command,
            cfg,
            msg,
            args_text,
            ctx.ambient_context,
            topic_store,
            chat_prefs,
            resolved_scope=resolved_scope,
            scope_chat_ids=scope_chat_ids,
            invoked_as=command_id,
        )
        task_group.start_soon(handler)
        return True

    return False


async def _drain_backlog(cfg: TelegramBridgeConfig, offset: int | None) -> int | None:
    drained = 0
    while True:
        updates = await cfg.bot.get_updates(
            offset=offset,
            timeout_s=0,
            allowed_updates=["message", "callback_query"],
        )
        if updates is None:
            logger.info("startup.backlog.failed")
            return offset
        logger.debug("startup.backlog.updates", updates=updates)
        if not updates:
            if drained:
                logger.info("startup.backlog.drained", count=drained)
            return offset
        offset = updates[-1].update_id + 1
        drained += len(updates)


async def _cleanup_orphan_progress(cfg: TelegramBridgeConfig) -> None:
    """Edit orphan progress messages from a prior instance to show interrupted.

    #746: failures are expected — the orphan may have been deleted, or the id
    may not be editable. The HTTP layer already logs each one once at the
    right level (INFO ``telegram.benign_rejection`` for a vanished message,
    ERROR for anything genuine), so a per-orphan failure is DEBUG here with
    the popped reason. ``startup.orphan_cleanup.edited`` is logged only when
    the edit actually succeeded, and one INFO ``startup.orphan_cleanup.done``
    summarises the pass.
    """
    config_path = cfg.runtime.config_path
    if config_path is None:
        return
    from .progress_persistence import (
        NOTIFY_KEY,
        TRIGGER_KEY,
        clear_all_progress,
        load_active_progress,
        resolve_progress_path,
    )

    progress_path = resolve_progress_path(config_path)
    entries = load_active_progress(progress_path)
    if not entries:
        return
    logger.info("startup.orphan_cleanup", count=len(entries))
    edited = failed = skipped = notify_deleted = 0
    pop = getattr(cfg.bot, "pop_edit_error", None)
    for entry in entries.values():
        chat_id = entry.get("chat_id")
        message_id = entry.get("message_id")
        # #1084: the card's buttons go below, so its "Action required" push
        # would point at nothing to tap — delete it, whatever the edit does.
        notify_id = entry.get(NOTIFY_KEY)
        if chat_id is not None and notify_id is not None:
            notify_deleted += await _delete_orphan_notify(cfg, chat_id, notify_id)
        if chat_id is None or message_id is None:
            skipped += 1
            continue
        trigger_hint = _trigger_restart_hint(entry.get(TRIGGER_KEY))  # #1515
        try:
            cid, mid = int(chat_id), int(message_id)
            result = await cfg.bot.edit_message_text(
                chat_id=cid,
                message_id=mid,
                # #1439: say what to do, not just what happened.
                text=(
                    f"\u26a0\ufe0f {trigger_hint}"
                    if trigger_hint
                    else f"\u26a0\ufe0f {INTERRUPTED} \u2014"
                    " send your message again to carry on."
                ),
            )
        except Exception:  # noqa: BLE001 — corrupt entry (int()) or an unexpected raise
            failed += 1
            logger.debug(
                "startup.orphan_cleanup.edit_failed",
                chat_id=chat_id,
                message_id=message_id,
                exc_info=True,
            )
            continue
        if result is None:
            failed += 1
            # The #598 reason is keyed on the ints that were sent.
            reason = pop(cid, mid) if callable(pop) else None
            logger.debug(
                "startup.orphan_cleanup.edit_failed",
                chat_id=cid,
                message_id=mid,
                reason=reason,
            )
            continue
        # A Message, or SUPERSEDED (the winning op set the final state).
        edited += 1
        logger.debug("startup.orphan_cleanup.edited", chat_id=cid, message_id=mid)
    logger.info(
        "startup.orphan_cleanup.done",
        count=len(entries),
        edited=edited,
        failed=failed,
        skipped=skipped,
        notify_deleted=notify_deleted,
    )
    clear_all_progress(progress_path)


async def _delete_orphan_notify(
    cfg: TelegramBridgeConfig, chat_id: Any, message_id: Any
) -> int:
    """#1084: delete an orphan card's approval push. 1 when it went, else 0;
    a failure (already deleted, too old, corrupt id) is DEBUG, like an
    orphan edit (#746)."""
    try:
        cid, mid = int(chat_id), int(message_id)
        with message_kind("approval_notify"):
            ok = await cfg.bot.delete_message(chat_id=cid, message_id=mid)
    except Exception:  # noqa: BLE001 — corrupt entry (int()) or an unexpected raise
        logger.debug(
            "startup.orphan_cleanup.notify_delete_failed",
            chat_id=chat_id,
            message_id=message_id,
            exc_info=True,
        )
        return 0
    if not ok:
        logger.debug(
            "startup.orphan_cleanup.notify_delete_failed",
            chat_id=cid,
            message_id=mid,
        )
        return 0
    logger.debug("startup.orphan_cleanup.notify_deleted", chat_id=cid, message_id=mid)
    return 1


def _init_quarantine_store(config_path: Path) -> None:
    """#631 (T6): eagerly initialise the process-wide ``QuarantineStore``
    singleton from the ACTUAL loaded config path, once, before polling
    starts — mirrors the offset-persistence init just above.

    Without this, ``get_quarantine_store()`` lazily resolves the path from
    ``UNTETHER_CONFIG_PATH``/HOME default on first use, which is wrong
    when settings were loaded from an explicit non-env path. Doing it
    eagerly at startup also surfaces a corrupt state file in startup logs
    instead of mid-run.

    ``QuarantineStore.load()`` already survives corrupt JSON internally
    (it logs and falls back to an empty store) — the except below only
    guards against truly unexpected errors. Startup must never fail
    because of this file; the lazy accessor remains the fallback.
    """
    try:
        from ..session_quarantine import (
            QuarantineStore,
            resolve_quarantine_path,
            set_quarantine_store,
        )

        set_quarantine_store(QuarantineStore.load(resolve_quarantine_path(config_path)))
    except Exception:  # noqa: BLE001 — startup must never fail because of
        # this file; the lazy accessor (get_quarantine_store()) remains
        # the fallback.
        logger.warning("quarantine.startup_init_failed", exc_info=True)


def _pending_finals_kick(cfg: TelegramBridgeConfig) -> Callable[[], None] | None:
    pending = getattr(cfg.exec_cfg.transport, "pending_finals", None)
    return pending.kick if isinstance(pending, PendingFinals) else None


async def poll_updates(
    cfg: TelegramBridgeConfig,
    *,
    sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
) -> AsyncIterator[TelegramIncomingUpdate]:
    from .. import sdnotify
    from .offset_persistence import (
        DebouncedOffsetWriter,
        load_last_update_id,
        resolve_offset_path,
    )

    config_path = cfg.runtime.config_path
    offset: int | None = None
    offset_writer: DebouncedOffsetWriter | None = None
    if config_path is not None:
        offset_path = resolve_offset_path(config_path)
        saved = load_last_update_id(offset_path)
        if saved is not None:
            offset = saved + 1
            logger.info(
                "startup.offset.resumed",
                last_update_id=saved,
                path=str(offset_path),
            )
        offset_writer = DebouncedOffsetWriter(offset_path)
        _init_quarantine_store(config_path)

    offset = await _drain_backlog(cfg, offset)
    await _cleanup_orphan_progress(cfg)
    await _send_startup(cfg)

    # #927: one INFO `service.detected` line (rollout evidence). Never raises.
    from ..service_manager import log_service_detection

    log_service_detection()

    # Signal systemd that Untether is ready to receive traffic. No-op on
    # non-systemd runs (NOTIFY_SOCKET absent). See #287.
    if sdnotify.notify("READY=1"):
        logger.debug("sdnotify.ready")

    try:
        async for msg in poll_incoming(
            cfg.bot,
            chat_ids=lambda: _allowed_chat_ids(cfg),
            offset=offset,
            sleep=sleep,
            on_offset_advanced=(
                offset_writer.note if offset_writer is not None else None
            ),
            on_poll_ok=_pending_finals_kick(cfg),
            user_ids=lambda: cfg.allowed_user_ids,
        ):
            yield msg
    finally:
        if offset_writer is not None:
            offset_writer.flush()


@dataclass(slots=True, eq=False)
class _SentIn:
    """#1960: the project and the ``/agent`` default of the chat or topic when
    an upload (an album: its first part) came, after the settings sent before
    it. Not ``known`` when those weren't saved in time."""

    context: RunContext | None = None
    engine: EngineId | None = None
    known: bool = False
    looked: anyio.Event = field(default_factory=anyio.Event)


@dataclass(slots=True)
class _MediaGroupState:
    messages: list[TelegramIncomingMessage]
    placed: Callable[[], None]
    sent_in: _SentIn = field(default_factory=_SentIn)
    token: int = 0
    last_at: float = 0.0
    dropped_by: str | None = None


@dataclass(slots=True, eq=False)
class _TopicSwitch:
    """#1949: a message with a ``/<project>`` in a topic, from the moment it no
    longer waits for more text until the topic has that project, or won't."""

    message_id: int
    landed: Callable[[], None]
    # What it was to be switched to, once known.
    wants: RunContext | None = None
    bound: bool = False
    # When it was over and its sender had been told.
    ended_at: float = float("inf")

    def decide(self, bound: bool) -> None:
        self.bound = bound
        self.landed()


@dataclass(slots=True)
class _PendingPrompt:
    msg: TelegramIncomingMessage
    text: str
    ambient_context: RunContext | None
    chat_project: str | None
    topic_key: tuple[int, int] | None
    chat_session_key: tuple[int, int | None] | None
    reply_ref: MessageRef | None
    reply_id: int | None
    is_voice_transcribed: bool
    forwards: list[tuple[int, str]]
    cancel_scope: anyio.CancelScope | None = None
    # #794: ids of earlier prompt messages whose text was merged into this one.
    merged_message_ids: list[int] = field(default_factory=list)
    # #775: "steer"/"queue" from `/steer <text>` / `/queue <text>`.
    followup_override: str | None = None
    # #1804: a settings command sent before it (``/ctx set``) hadn't landed
    # when ``ambient_context`` was read: read it again once it has.
    settings_pending: bool = False
    # #1895: the engine's own ``/compact``.
    compact_command: bool = False
    # #1949: the text of the first message, once others were merged into it.
    first_text: str | None = None
    topic_switch: _TopicSwitch | None = None


@dataclass(frozen=True, slots=True)
class TelegramMsgContext:
    chat_id: int
    thread_id: int | None
    reply_id: int | None
    reply_ref: MessageRef | None
    topic_key: tuple[int, int] | None
    chat_session_key: tuple[int, int | None] | None
    stateful_mode: bool
    chat_project: str | None
    ambient_context: RunContext | None


@dataclass(frozen=True, slots=True)
class MessageClassification:
    text: str
    command_id: str | None
    args_text: str
    is_cancel: bool
    is_forward_candidate: bool
    is_media_group_document: bool


@dataclass(frozen=True, slots=True)
class TelegramCommandContext:
    cfg: TelegramBridgeConfig
    msg: TelegramIncomingMessage
    args_text: str
    ambient_context: RunContext | None
    topic_store: TopicStateStore | None
    chat_prefs: ChatPrefsStore | None
    resolved_scope: str | None
    scope_chat_ids: frozenset[int]
    reply: Callable[..., Awaitable[None]]
    task_group: TaskGroup
    running_tasks: RunningTasks | None = None
    chat_session_store: ChatSessionStore | None = None
    chat_session_key: tuple[int, int | None] | None = None
    scheduler: ThreadScheduler | None = None
    # #1959: behind a switch, what looks up ``ambient_context`` once that is
    # through (True: the command isn't run, and its sender was told).
    settled_context: Callable[[], Awaitable[tuple[bool, RunContext | None]]] | None = (
        None
    )


def _classify_message(
    msg: TelegramIncomingMessage, *, files_enabled: bool
) -> MessageClassification:
    text = msg.text
    command_id, args_text = parse_slash_command(text)
    is_forward_candidate = (
        _is_forwarded(msg.raw)
        and msg.document is None
        and msg.voice is None
        and msg.media_group_id is None
    )
    is_media_group_document = (
        files_enabled and msg.document is not None and msg.media_group_id is not None
    )
    return MessageClassification(
        text=text,
        command_id=command_id,
        args_text=args_text,
        is_cancel=is_cancel_command(text),
        is_forward_candidate=is_forward_candidate,
        is_media_group_document=is_media_group_document,
    )


@dataclass(slots=True)
class TelegramLoopState:
    running_tasks: RunningTasks
    pending_prompts: dict[ForwardKey, _PendingPrompt]
    media_groups: dict[tuple[int, str], _MediaGroupState]
    command_ids: set[str]
    reserved_commands: set[str]
    reserved_chat_commands: set[str]
    transport_snapshot: dict[str, object] | None
    topic_store: TopicStateStore | None
    chat_session_store: ChatSessionStore | None
    chat_prefs: ChatPrefsStore | None
    resolved_topics_scope: str | None
    topics_chat_ids: frozenset[int]
    bot_username: str | None
    forward_coalesce_s: float
    media_group_debounce_s: float
    transport_id: str | None
    seen_update_ids: set[int]
    seen_update_order: deque[int]
    seen_message_keys: set[MessageKey]
    seen_messages_order: deque[MessageKey]
    # #894: last-seen ``[triggers] enabled`` (startup, then each reload) so a
    # reload flipping it on is flagged restart-required exactly once. A
    # failed startup init resets it to False (nothing is running).
    triggers_enabled: bool = False
    # #894: ``trigger.*.chat_fallback`` findings already logged, so reloads
    # don't repeat the warning.
    trigger_chat_fallbacks_warned: set[TriggerChatFallback] = field(default_factory=set)
    # #1142: ``trigger.cron.inherits_bypass`` / ``trigger.webhook.*`` audit
    # findings already logged, so reloads don't repeat them.
    trigger_permission_risks_warned: set[TriggerRisk] = field(default_factory=set)
    # #1118: compat-mode webhooks already warned about (log + one notice).
    trigger_strict_changes_warned: set[StrictWebhookChange] = field(default_factory=set)
    # #1219: the chmod fixes last warned about, so an unchanged reload
    # doesn't repeat the warning or the notice.
    config_permission_fixes: tuple[str, ...] = ()
    # #1117: invalid trigger entries / the block-level error already announced
    # in Telegram, so a reload of unrelated keys doesn't repeat the notice.
    trigger_invalid_notified: set[InvalidTrigger] = field(default_factory=set)
    trigger_block_error_notified: str | None = None
    # #1146: refused ``auth="none"`` webhook ids already announced; whether
    # that refusal kept the webhook server down at start-up (it stays down
    # until a restart); and whether the whole [triggers] block failed at
    # start-up (a reload then needs a restart for that reason, not because
    # ``triggers.enabled`` was touched).
    trigger_refused_notified: set[str] = field(default_factory=set)
    webhook_server_refused: bool = False
    triggers_init_failed: bool = False


# #1146: the restart reason a reload names after [triggers] failed at start-up.
_TRIGGERS_INIT_FAILED_RESTART_REASON = (
    "triggers failed at start-up, so no crons or webhooks are running"
)


def _triggers_enable_needs_restart(
    *, previous: bool, current: bool, running: bool
) -> bool:
    """#894: whether a reload's ``[triggers] enabled`` value needs a restart.

    The cron scheduler and webhook server only start at startup, so turning
    ``enabled`` on is a no-op until restart when nothing is running. Only
    the off→on edge is flagged (not every later reload). Turning it off is
    hot (``TriggerManager.update`` clears every cron and route), and so is
    turning it back on while the scheduler from startup is still running.
    """
    return current and not previous and not running


if TYPE_CHECKING:
    from ..permission_audit import TriggerRisk
    from ..runner_bridge import RunningTasks
    from ..transport_runtime import TransportRuntime
    from ..triggers.manager import TriggerManager
    from ..triggers.settings import (
        InvalidTrigger,
        StrictWebhookChange,
        TriggerChatFallback,
        TriggersSettings,
    )


_FORWARD_FIELDS = (
    "forward_origin",
    "forward_from",
    "forward_from_chat",
    "forward_from_message_id",
    "forward_sender_name",
    "forward_signature",
    "forward_date",
    "is_automatic_forward",
)


def _forward_key(msg: TelegramIncomingMessage) -> ForwardKey:
    return (msg.chat_id, msg.thread_id or 0, msg.sender_id or 0)


def _is_forwarded(raw: dict[str, object] | None) -> bool:
    if not isinstance(raw, dict):
        return False
    return any(raw.get(name) is not None for name in _FORWARD_FIELDS)


def _forward_fields_present(raw: dict[str, object] | None) -> list[str]:
    if not isinstance(raw, dict):
        return []
    return [name for name in _FORWARD_FIELDS if raw.get(name) is not None]


def _merge_block_reason(existing: _PendingPrompt, new: _PendingPrompt) -> str | None:
    """Why ``existing`` can't be folded into ``new`` (None when it can, #794).

    Prompts are merged only when they would have run the same way on their
    own: same reply target (a reply carries its own resume token), same
    topic / session / context, same voice-transcript status. A later prompt
    led by a directive (``/engine``, ``/project``, ``@branch``) is kept apart
    too — merged behind the earlier text its directive would no longer lead
    the prompt and would be silently ignored.
    """
    if existing.reply_id != new.reply_id:
        return "reply_target"
    if (
        existing.topic_key != new.topic_key
        or existing.chat_session_key != new.chat_session_key
        or existing.chat_project != new.chat_project
        or existing.ambient_context != new.ambient_context
    ):
        return "context"
    if existing.is_voice_transcribed != new.is_voice_transcribed:
        return "voice"
    if existing.followup_override != new.followup_override:
        # #775: a `/steer <text>` and a plain (or `/queue`) prompt must not
        # share a run — the override would apply to both texts.
        return "followup_mode"
    if new.text.lstrip().startswith(("/", "@")):
        return "directive"
    return None


# #807: session-control commands drop a pending coalesced prompt (with a
# notice) instead of flushing it — flushing would only start the prompt for
# the command to kill it, or run it in the session the user is leaving.
_SESSION_CONTROL_COMMANDS = frozenset({"cancel", "new", "continue"})
# #1959: these don't look at the chat's or topic's project or engine, so they
# wait for no switch. Any other command does, also a plugin's.
_CONTEXT_FREE_COMMANDS = frozenset(
    {"auth", "export", "health", "ping", "restart", "stats", "threads", "verbose"}
)


def _names_its_project(resolved: ResolvedMessage, here: RunContext | None) -> bool:
    """#1959: whether a message names another project than the topic's (*here*)
    itself, or replies to one that does."""
    named = resolved.context.project if resolved.context else None
    return resolved.context_source == "reply_ctx" or named != (
        here.project if here else None
    )


def _arrival_scope(
    msg: TelegramIncomingMessage,
    chat_session_key: tuple[int, int | None] | None,
    topic_key: tuple[int, int] | None,
) -> arrival_order.Scope:
    """#1164: prompts that can share a session keep their arrival order: the
    chat and thread, plus the per-sender key in groups (so another member's
    first message is never held behind this one's follow-ups). With no
    session scope at all (stateless) each sender keeps their own order."""
    owner: object = chat_session_key
    if chat_session_key is None and topic_key is None:
        owner = ("sender", msg.sender_id)
    return (msg.chat_id, msg.thread_id, owner)


def _reply_targets_running_progress(
    running_tasks: Mapping[MessageRef, object],
    chat_id: int,
    reply_id: int | None,
) -> bool:
    """#904: True when the reply is to a still-running task's progress
    message. Its tool list and elapsed time are not useful reply context —
    the prompt is routed to that task (or steered into it) anyway."""
    if reply_id is None:
        return False
    from ..runner_bridge import running_task_shows_progress

    ref = MessageRef(channel_id=chat_id, message_id=reply_id)
    task = running_tasks.get(ref)
    return task is not None and running_task_shows_progress(task, ref)


def _is_prompt_directive(command_id: str, reserved_commands: set[str]) -> bool:
    """True for ``/<engine>`` and ``/<project>`` — prompt directives, not
    commands. They run as prompts and meet the #794 merge rules instead of
    the #807 command barrier."""
    return command_id in reserved_commands and command_id not in RESERVED_COMMAND_IDS


_COMMAND_TOKEN_RE = re.compile(r"/(\w[\w-]*)(?:@\w+)?")


def _is_compact_command(text: str, reserved_commands: set[str]) -> bool:
    """#1895: *text* is the engine's ``/compact``, also behind ``/<engine>``,
    ``/<project>`` or ``@branch``. A skill isn't meant: it takes the text and
    forwards sent right behind it."""
    for token in text.split():
        if token.startswith("@"):
            continue
        match = _COMMAND_TOKEN_RE.fullmatch(token)
        command = match[1].lower() if match is not None else ""
        if not _is_prompt_directive(command, reserved_commands):
            return command == "compact"
    return False


def _apply_command_barrier(
    coalescer: ForwardCoalescer,
    key: ForwardKey,
    *,
    command_id: str | None,
    is_cancel: bool,
    reserved_commands: set[str],
) -> tuple[_PendingPrompt, str] | None:
    """Make a command a barrier for the coalesce window (#807).

    ``/cancel``, ``/new`` and ``/continue`` drop the pending prompt and
    return it with the command name, so the caller can tell the user. Any
    other command flushes it first — best-effort ordering: the prompt is
    dispatched before the command is handled, but its run starts via
    ``start_soon`` and awaits prefs/context, so a ``/model`` or ``/planmode``
    right behind it can still apply to it. Prompt directives (``/<engine>``, ``/<project>``) and ``/steer <text>`` (already
    split to ``command_id=None``) are prompts and are left alone.
    """
    command = "cancel" if is_cancel else command_id
    if command is None:
        return None
    if command in _SESSION_CONTROL_COMMANDS:
        dropped = coalescer.drop(key, reason=command)
        return (dropped, command) if dropped is not None else None
    if not _is_prompt_directive(command, reserved_commands):
        coalescer.flush(key, reason="command")
    return None


@dataclass(slots=True, eq=False)
class _InLine:
    """A message in a chat's voice line (#1285): transcribing, or behind one.
    #1914: or an upload (an album: its first caption) that isn't saved yet."""

    msg: TelegramIncomingMessage
    scope: anyio.CancelScope = field(default_factory=anyio.CancelScope)
    # Past the wait for a ``/listen``: a later stage drops or runs it.
    routing: bool = False
    # #1914: its files are being saved.
    upload: bool = False


def _dropped_prompt_notice(pending: _PendingPrompt, *, command: str) -> str:
    count = len(pending.merged_message_ids) + 1 + len(pending.forwards)
    return dropped_notice(count, command=command)


def _format_forwarded_prompt(forwarded: list[str], prompt: str) -> str:
    if not forwarded:
        return prompt
    separator = "\n\n"
    forward_block = separator.join(forwarded)
    if prompt.strip():
        return f"{prompt}{separator}{forward_block}"
    return forward_block


class ForwardCoalescer:
    def __init__(
        self,
        *,
        task_group: TaskGroup,
        debounce_s: float,
        sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
        dispatch: Callable[[_PendingPrompt], Awaitable[None]],
        pending: dict[ForwardKey, _PendingPrompt],
    ) -> None:
        self._task_group = task_group
        self._debounce_s = debounce_s
        self._sleep = sleep
        self._dispatch = dispatch
        self._pending = pending

    def flush(self, key: ForwardKey, *, reason: str) -> bool:
        """Dispatch the prompt pending for ``key`` now (#807).

        Returns whether anything was pending. Used as a best-effort barrier
        ahead of a command: the prompt is dispatched before the command is
        handled, but dispatch runs via ``start_soon`` and awaits prefs /
        context, so a setting command right behind it may still apply to it.
        """
        pending = self._pending.get(key)
        if pending is None:
            return False
        self._flush(key, pending, reason=reason)
        return True

    def drop(self, key: ForwardKey, *, reason: str) -> _PendingPrompt | None:
        """Discard the prompt pending for ``key`` without dispatching it (#807).

        Returns the dropped prompt so the caller can tell the user — a
        pending prompt must never vanish silently (#794).
        """
        pending = self._pending.pop(key, None)
        if pending is None:
            return None
        if pending.cancel_scope is not None:
            pending.cancel_scope.cancel()
        logger.info(
            "forward.prompt.dropped",
            chat_id=pending.msg.chat_id,
            thread_id=pending.msg.thread_id,
            sender_id=pending.msg.sender_id,
            message_id=pending.msg.message_id,
            merged_message_ids=pending.merged_message_ids,
            merged_count=len(pending.merged_message_ids) + 1,
            forward_count=len(pending.forwards),
            reason=reason,
        )
        return pending

    def schedule(self, pending: _PendingPrompt) -> None:
        if pending.msg.sender_id is None:
            logger.debug(
                "forward.prompt.bypass",
                chat_id=pending.msg.chat_id,
                thread_id=pending.msg.thread_id,
                sender_id=pending.msg.sender_id,
                message_id=pending.msg.message_id,
                reason="missing_sender",
            )
            self._task_group.start_soon(self._dispatch, pending)
            return
        if self._debounce_s <= 0:
            logger.debug(
                "forward.prompt.bypass",
                chat_id=pending.msg.chat_id,
                thread_id=pending.msg.thread_id,
                sender_id=pending.msg.sender_id,
                message_id=pending.msg.message_id,
                reason="disabled",
            )
            self._task_group.start_soon(self._dispatch, pending)
            return
        key = _forward_key(pending.msg)
        existing = self._pending.get(key)
        if pending.compact_command:
            # #1895: what is merged into it becomes its argument, and is lost
            # as a prompt. It runs now, on its own.
            if existing is not None:
                self._flush(key, existing, reason="compact")
            self._flush(key, pending, reason="compact")
            return
        if existing is not None:
            # #794: a newer prompt inside the window used to *replace* the
            # pending one, silently dropping its text. Merge it instead, or,
            # when the two can't share a run, send the earlier one now.
            reason = _merge_block_reason(existing, pending)
            if reason is None:
                self._merge(existing, pending)
            else:
                self._flush(key, existing, reason=reason)
        self._pending[key] = pending
        logger.debug(
            "forward.prompt.schedule",
            chat_id=pending.msg.chat_id,
            thread_id=pending.msg.thread_id,
            sender_id=pending.msg.sender_id,
            message_id=pending.msg.message_id,
            debounce_s=self._debounce_s,
        )
        self._reschedule(key, pending)

    def _merge(self, existing: _PendingPrompt, pending: _PendingPrompt) -> None:
        """Fold ``existing`` into ``pending``: its text goes first, its
        forwards are kept. The run anchors on the newer message."""
        if existing.cancel_scope is not None:
            existing.cancel_scope.cancel()
        parts = [text for text in (existing.text, pending.text) if text.strip()]
        pending.text = "\n\n".join(parts)
        pending.first_text = (
            existing.text if existing.first_text is None else existing.first_text
        )
        pending.forwards = [*existing.forwards, *pending.forwards]
        pending.settings_pending |= existing.settings_pending  # #1959
        # #1822: the merged prompt is as old as its first part.
        pending.msg = replace(
            pending.msg,
            received_at=min(existing.msg.received_at, pending.msg.received_at),
        )
        pending.merged_message_ids = [
            *existing.merged_message_ids,
            existing.msg.message_id,
            *pending.merged_message_ids,
        ]
        arrival_mode.join(
            pending.msg.chat_id, (existing.msg.message_id, pending.msg.message_id)
        )
        logger.info(
            "forward.prompt.merged",
            chat_id=pending.msg.chat_id,
            thread_id=pending.msg.thread_id,
            sender_id=pending.msg.sender_id,
            message_id=pending.msg.message_id,
            merged_message_ids=pending.merged_message_ids,
            merged_count=len(pending.merged_message_ids) + 1,
            forward_count=len(pending.forwards),
            text_len=len(pending.text),
        )

    def _flush(self, key: ForwardKey, pending: _PendingPrompt, *, reason: str) -> None:
        """Dispatch a pending prompt now, without waiting out its window."""
        if self._pending.get(key) is pending:
            self._pending.pop(key, None)
        if pending.cancel_scope is not None:
            pending.cancel_scope.cancel()
        logger.info(
            "forward.prompt.flushed",
            chat_id=pending.msg.chat_id,
            thread_id=pending.msg.thread_id,
            sender_id=pending.msg.sender_id,
            message_id=pending.msg.message_id,
            merged_count=len(pending.merged_message_ids) + 1,
            forward_count=len(pending.forwards),
            reason=reason,
        )
        self._task_group.start_soon(self._dispatch, pending)

    def attach_forward(self, msg: TelegramIncomingMessage) -> None:
        if msg.sender_id is None:
            logger.debug(
                "forward.message.ignored",
                chat_id=msg.chat_id,
                thread_id=msg.thread_id,
                sender_id=msg.sender_id,
                message_id=msg.message_id,
                reason="missing_sender",
            )
            return
        key = _forward_key(msg)
        pending = self._pending.get(key)
        if pending is None:
            logger.debug(
                "forward.message.ignored",
                chat_id=msg.chat_id,
                thread_id=msg.thread_id,
                sender_id=msg.sender_id,
                message_id=msg.message_id,
                reason="no_pending_prompt",
            )
            return
        text = msg.text
        if not text.strip():
            logger.debug(
                "forward.message.ignored",
                chat_id=msg.chat_id,
                thread_id=msg.thread_id,
                sender_id=msg.sender_id,
                message_id=msg.message_id,
                reason="empty_text",
            )
            return
        pending.forwards.append((msg.message_id, text))
        arrival_mode.join(msg.chat_id, (pending.msg.message_id, msg.message_id))
        logger.debug(
            "forward.message.attached",
            chat_id=msg.chat_id,
            thread_id=msg.thread_id,
            sender_id=msg.sender_id,
            message_id=msg.message_id,
            prompt_message_id=pending.msg.message_id,
            forward_count=len(pending.forwards),
            forward_fields=_forward_fields_present(msg.raw),
            forward_date=msg.raw.get("forward_date") if msg.raw else None,
            message_date=msg.raw.get("date") if msg.raw else None,
            text_len=len(text),
        )
        self._reschedule(key, pending)

    def _reschedule(self, key: ForwardKey, pending: _PendingPrompt) -> None:
        if pending.cancel_scope is not None:
            pending.cancel_scope.cancel()
        pending.cancel_scope = None
        self._task_group.start_soon(self._debounce_prompt_run, key, pending)

    async def _debounce_prompt_run(
        self,
        key: ForwardKey,
        pending: _PendingPrompt,
    ) -> None:
        try:
            with anyio.CancelScope() as scope:
                pending.cancel_scope = scope
                await self._sleep(self._debounce_s)
        except anyio.get_cancelled_exc_class():
            return
        if self._pending.get(key) is not pending:
            return
        self._pending.pop(key, None)
        logger.debug(
            "forward.prompt.run",
            chat_id=pending.msg.chat_id,
            thread_id=pending.msg.thread_id,
            sender_id=pending.msg.sender_id,
            message_id=pending.msg.message_id,
            forward_count=len(pending.forwards),
            merged_count=len(pending.merged_message_ids) + 1,
            debounce_s=self._debounce_s,
        )
        await self._dispatch(pending)


@dataclass(frozen=True, slots=True)
class ResumeDecision:
    resume_token: ResumeToken | None
    handled_by_running_task: bool


class ResumeResolver:
    def __init__(
        self,
        *,
        cfg: TelegramBridgeConfig,
        task_group: TaskGroup,
        running_tasks: Mapping[MessageRef, object],
        enqueue_resume: Callable[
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
        topic_store: TopicStateStore | None,
        chat_session_store: ChatSessionStore | None,
    ) -> None:
        self._cfg = cfg
        self._task_group = task_group
        self._running_tasks = running_tasks
        self._enqueue_resume = enqueue_resume
        self._topic_store = topic_store
        self._chat_session_store = chat_session_store
        # #1935: chats (or topics) told about the update; two projects can
        # start before either has saved its session.
        self._told_update: set[tuple[int, int | None]] = set()

    async def resolve(
        self,
        *,
        resume_token: ResumeToken | None,
        reply_id: int | None,
        chat_id: int,
        user_msg_id: int,
        thread_id: int | None,
        chat_session_key: tuple[int, int | None] | None,
        topic_key: tuple[int, int] | None,
        engine_for_session: EngineId,
        prompt_text: str,
        reply_quote_text: str | None = None,
        reply_reference_text: str | None = None,
        superseded: Callable[[], bool] | None = None,
        received_at: float | None = None,
        context: RunContext | None = None,
    ) -> ResumeDecision:
        if resume_token is not None:
            return ResumeDecision(
                resume_token=resume_token, handled_by_running_task=False
            )
        if reply_id is not None:
            running_task = self._running_tasks.get(
                MessageRef(channel_id=chat_id, message_id=reply_id)
            )
            if running_task is not None:
                prompt_text = append_reply_context(
                    prompt_text,
                    selected_quote=reply_quote_text,
                    reply_text=strip_reply_routing_lines(
                        reply_reference_text,
                        is_resume_line=self._cfg.runtime.is_resume_line,
                    ),
                )
                placed = arrival_order.arrive(chat_id, thread_id)  # #1822

                async def send(*args: Any) -> None:
                    try:
                        await send_with_resume(*args)
                    finally:
                        placed()

                self._task_group.start_soon(
                    send,
                    self._cfg,
                    # #1717: a /new while the queued card is sent drops it.
                    partial(
                        self._enqueue_resume,
                        superseded=superseded,
                        received_at=received_at,
                    )
                    if superseded is not None
                    else self._enqueue_resume,
                    running_task,
                    chat_id,
                    user_msg_id,
                    thread_id,
                    chat_session_key,
                    prompt_text,
                )
                return ResumeDecision(resume_token=None, handled_by_running_task=True)
        resume_token = await self.stored_token(
            chat_session_key=chat_session_key,
            topic_key=topic_key,
            engine_for_session=engine_for_session,
            context=context,
        )
        return ResumeDecision(resume_token=resume_token, handled_by_running_task=False)

    async def stored_token(
        self,
        *,
        chat_session_key: tuple[int, int | None] | None,
        topic_key: tuple[int, int] | None,
        engine_for_session: EngineId,
        context: RunContext | None = None,
    ) -> ResumeToken | None:
        """The topic's (else the chat's) stored session for this engine, in
        ``context``'s project if the engine can't take it to another."""
        if self._topic_store is not None and topic_key is not None:
            stored = await self._topic_store.get_session_resume(
                topic_key[0],
                topic_key[1],
                engine_for_session,
                context=context,
            )
            if stored is not None:
                return stored
        if self._chat_session_store is not None and chat_session_key is not None:
            return await self._chat_session_store.get_session_resume(
                chat_session_key[0],
                chat_session_key[1],
                engine_for_session,
                context=context,
            )
        return None

    async def new_session_note(
        self,
        *,
        chat_session_key: tuple[int, int | None] | None,
        topic_key: tuple[int, int] | None,
        engine_for_session: EngineId,
        context: RunContext | None,
    ) -> str | None:
        """One line when a run started a new session because the saved one
        belongs to another project. Ask before the new one is saved."""
        there: RunContext | None = None
        if self._topic_store is not None and topic_key is not None:
            there = await self._topic_store.session_kept_elsewhere(
                *topic_key, engine_for_session, context
            )
        elif self._chat_session_store is not None and chat_session_key is not None:
            there = await self._chat_session_store.session_kept_elsewhere(
                *chat_session_key, engine_for_session, context
            )
        told = topic_key or chat_session_key
        if there is None or (there is BEFORE_SLOTS and told in self._told_update):
            return None
        if there is BEFORE_SLOTS and told is not None:
            self._told_update.add(told)
        logger.info(
            "session.kept_elsewhere",
            engine=engine_for_session,
            before_update=there is BEFORE_SLOTS,
        )
        if there is BEFORE_SLOTS:
            return (
                "🆕 Antigravity started a new conversation because of the Untether"
                " update. The resume line of an old answer brings the old one back."
            )
        runtime = self._cfg.runtime
        place = (
            f"your session in {_format_context(runtime, there)}"
            if there.project is not None
            else "your earlier session"
        )
        return f"🆕 Started a new session here. Switch back to carry on {place}."


class MediaGroupBuffer:
    def __init__(
        self,
        *,
        task_group: TaskGroup,
        debounce_s: float,
        sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
        cfg: TelegramBridgeConfig,
        chat_prefs: ChatPrefsStore | None,
        topic_store: TopicStateStore | None,
        bot_username: str | None,
        command_ids: Callable[[], set[str]],
        reserved_chat_commands: set[str],
        groups: dict[tuple[int, str], _MediaGroupState],
        run_prompt_from_upload: Callable[
            [TelegramIncomingMessage, str, ResolvedMessage], Awaitable[None]
        ],
        resolve_prompt_message: Callable[..., Awaitable[ResolvedMessage | None]],
        settled_in_line: Callable[
            [TelegramIncomingMessage, _SentIn], Awaitable[tuple[bool, Any]]
        ],
        track_upload: Callable[
            [TelegramIncomingMessage, Callable[[], None]],
            tuple[anyio.CancelScope, Callable[[], None]],
        ],
    ) -> None:
        self._task_group = task_group
        self._settled_in_line = settled_in_line
        self._track_upload = track_upload
        self._debounce_s = debounce_s
        self._sleep = sleep
        self._cfg = cfg
        self._chat_prefs = chat_prefs
        self._topic_store = topic_store
        self._bot_username = bot_username
        self._command_ids = command_ids
        self._reserved_chat_commands = reserved_chat_commands
        self._groups = groups
        self._dropped: deque[tuple[int, str]] = deque(maxlen=100)
        self._stopped_by: dict[tuple[int, int], list[_MediaGroupState]] = {}
        self._run_prompt_from_upload = run_prompt_from_upload
        self._resolve_prompt_message = resolve_prompt_message

    def add(self, msg: TelegramIncomingMessage) -> _SentIn | None:
        """What to fill in when *msg* is the first of its album."""
        if msg.media_group_id is None:
            return None
        key = (msg.chat_id, msg.media_group_id)
        if key in self._dropped:
            return None  # a late part
        state = self._groups.get(key)
        first = state is None
        if state is None:
            placed = arrival_order.arrive(msg.chat_id, msg.thread_id)  # #1822
            state = _MediaGroupState(messages=[], placed=placed)
            self._groups[key] = state
            self._task_group.start_soon(self._flush_media_group, key, placed)
        state.messages.append(msg)
        state.token += 1
        state.last_at = anyio.current_time()
        return state.sent_in if first else None

    def drop(self, msg: TelegramIncomingMessage, *, command: str) -> None:
        """#1872: ``/cancel`` or ``/new`` (*msg*) drops its sender's albums
        still being collected in this chat (or topic), as the #807 barrier
        does a prompt. Each says so once its window is over, so parts still
        on their way go with it."""
        in_topic = thread_filter_for(msg)
        dropped = self._stopped_by.setdefault((msg.chat_id, msg.message_id), [])
        for state in self._groups.values():
            first = state.messages[0]
            if (
                state.dropped_by is None
                and first.chat_id == msg.chat_id
                and first.sender_id == msg.sender_id
                and (in_topic is None or in_topic(first.thread_id))
            ):
                state.dropped_by = command
                state.placed()
                dropped.append(state)

    def drop_late_parts(self, msg: TelegramIncomingMessage) -> None:
        """#1914: *msg*'s album was dropped while it was being downloaded."""
        if msg.media_group_id is not None:
            self._dropped.append((msg.chat_id, msg.media_group_id))

    async def dropped_by(self, msg: TelegramIncomingMessage) -> bool:
        """Whether *msg* dropped an album that was meant for the bot."""
        dropped = self._stopped_by.pop((msg.chat_id, msg.message_id), [])
        return any([await self.meant(s.messages) for s in dropped])

    async def meant(self, messages: list[TelegramIncomingMessage]) -> bool:
        listen_mode = await resolve_listen_mode(
            chat_id=messages[0].chat_id,
            thread_id=messages[0].thread_id,
            chat_prefs=self._chat_prefs,
            topic_store=self._topic_store,
        )
        command_ids = self._command_ids()
        return listen_mode != "mentions" or any(
            should_trigger_run(
                msg,
                bot_username=self._bot_username,
                runtime=self._cfg.runtime,
                command_ids=command_ids,
                reserved_chat_commands=self._reserved_chat_commands,
            )
            for msg in messages
        )

    async def _flush_media_group(
        self, key: tuple[int, str], placed: Callable[[], None]
    ) -> None:
        try:
            await self._flush_when_complete(key, placed)
        finally:
            placed()

    async def _flush_when_complete(
        self, key: tuple[int, str], placed: Callable[[], None]
    ) -> None:
        async def run_prompt(*args: Any) -> None:
            joined()  # the line, now: the run may last for hours
            await self._run_prompt_from_upload(*args)

        while True:
            state = self._groups.get(key)
            if state is None:
                return
            token = state.token
            # #1960: one window after its last part, not a new one from here.
            left = state.last_at + self._debounce_s - anyio.current_time()
            await self._sleep(max(0.0, left))
            state = self._groups.get(key)
            if state is None:
                return
            if state.token != token:
                continue
            messages = list(state.messages)
            # #1872: still in ``_groups``, where /cancel, /new and a late part
            # find it.
            await settings_barrier.wait_before(  # #1875
                key[0], messages[0].message_id, listen=True
            )
            meant = await self.meant(messages)
            if state.token != token:
                continue
            del self._groups[key]
            if state.dropped_by is not None:
                self._dropped.append(key)
            if not meant:
                return
            arrival_mode.join(key[0], [msg.message_id for msg in messages])
            captioned = [m for m in messages if m.text.strip()] or messages
            if state.dropped_by is not None:
                logger.info(
                    "media_group.dropped",
                    chat_id=key[0],
                    media_group_id=key[1],
                    command=state.dropped_by,
                    message_count=len(messages),
                )
                await make_reply(self._cfg, captioned[0])(
                    text=dropped_notice(1, command=state.dropped_by)
                )
                return
            scope, joined = self._track_upload(captioned[0], placed)
            arrival_order.UPLOADED.set(joined)
            try:
                with scope:
                    await handle_media_group(
                        self._cfg,
                        messages,
                        self._topic_store,
                        run_prompt,
                        partial(self._resolve_prompt_message, sent_in=state.sent_in),
                        settled_in_line=partial(
                            self._settled_in_line, sent_in=state.sent_in
                        ),
                    )
                logger.debug(
                    "media_group.flush.ok",
                    chat_id=key[0],
                    media_group_id=key[1],
                    message_count=len(messages),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "media_group.flush.failed",
                    error=str(exc),
                    error_type=exc.__class__.__name__,
                    chat_id=key[0],
                    media_group_id=key[1],
                    message_count=len(messages),
                )
                try:
                    reply = make_reply(self._cfg, messages[0])
                    await reply(
                        text="Couldn't process that upload group — please try again."
                    )
                except Exception:  # noqa: BLE001
                    logger.debug("media_group.flush.notify_failed")
            finally:
                joined()
            return


def _diff_keys(old: dict[str, object], new: dict[str, object]) -> list[str]:
    keys = set(old) | set(new)
    return sorted(key for key in keys if old.get(key) != new.get(key))


async def _wait_for_resume(running_task) -> ResumeToken | None:
    if running_task.resume is not None:
        return running_task.resume
    resume: ResumeToken | None = None

    async with anyio.create_task_group() as tg:

        async def wait_resume() -> None:
            nonlocal resume
            await running_task.resume_ready.wait()
            resume = running_task.resume
            tg.cancel_scope.cancel()

        async def wait_done() -> None:
            await running_task.done.wait()
            tg.cancel_scope.cancel()

        tg.start_soon(wait_resume)
        tg.start_soon(wait_done)

    return resume


def _queued_wait_note(resume_token: ResumeToken) -> str | None:
    """Explain WHY a queued follow-up is waiting, when knowable (#654).

    A follow-up that queues behind a Claude session lingering post-result
    (finishing background work under the liveness-aware ceiling, #646/#647)
    previously sat on a bare "queued" progress message for the whole hold —
    observed at 5m36s, permitted up to 30 min — with nothing telling the
    user why, or that /cancel was available. Returns ``None`` for engines
    with no live-session backend (#977), unknown
    sessions, and normal mid-run queues (where the active progress message
    above already explains itself).

    #781: with live sessions (#776) a follow-up to a session that is live
    and accepting input is written into that same process as soon as its
    current turn ends — background tasks keep running and are NOT waited
    for, so the note says that instead. The background-wait wording is kept
    for ``[watchdog] live_sessions = false`` and for live sessions that are
    already closing, where the follow-up really does resume after the
    process exits. The live note omits "/cancel to drop it": once the
    scheduler hands the job to the injector it is no longer in the
    cancellable queue.

    #1154: the live note shows only when the follow-up really waits behind
    a turn (an earlier follow-up written but not started yet). A live
    session idle between turns takes it straight away — the old check
    (post-result + accepting) is exactly that idle state, so a media group
    sent to an idle chat flashed "Queued … current turn ends" with nothing
    running.
    """
    backend = live_backend(resume_token.engine)
    if backend is None:
        return None
    try:
        info = backend.linger_info(resume_token.value)
        live = info is not None and backend.is_accepting(resume_token.value)
        waits_for_turn = live and backend.turn_pending(resume_token.value)
        # One that is being closed doesn't wait for its tasks: it stops them.
        closing = getattr(backend.get(resume_token.value), "closing", False)
    except Exception:  # noqa: BLE001 — the note is best-effort decoration;
        # a registry hiccup must never break the queued send itself.
        logger.debug("queued_note.linger_info_failed", exc_info=True)
        return None
    if info is None:
        return None
    post_result, bg_count = info
    if not post_result:
        return None
    if live:
        if not waits_for_turn:
            return None
        if bg_count > 0:
            return (
                f"⏳ Queued — sent as soon as {backend.display_name}'s current "
                f"turn ends (background tasks keep running)."
            )
        return (
            f"⏳ Queued — sent as soon as {backend.display_name}'s current turn ends."
        )
    if bg_count > 0 and not closing:
        plural = "s" if bg_count != 1 else ""
        return (
            f"⏳ Queued behind the previous run's {bg_count} background "
            f"task{plural} — starts when they finish, with context carried "
            f"over. /cancel to drop it."
        )
    return (
        "⏳ Queued — the previous run is still finishing up. Starts "
        "when it completes, with context carried over. /cancel to drop it."
    )


async def _send_queued_progress(
    cfg: TelegramBridgeConfig,
    *,
    chat_id: int,
    user_msg_id: int,
    thread_id: int | None,
    resume_token: ResumeToken,
    context: RunContext | None,
) -> MessageRef | None:
    tracker = ProgressTracker(engine=resume_token.engine)
    tracker.set_resume(resume_token)
    context_line = await queued_context_line(
        cfg.runtime, chat_id=chat_id, engine=resume_token.engine, context=context
    )
    state = tracker.snapshot(context_line=context_line)
    message = cfg.exec_cfg.presenter.render_progress(
        state,
        elapsed_s=0.0,
        label="queued",
    )
    # #654: when the queue reason is knowable (Claude session lingering
    # post-result over background work), say so instead of a bare "queued".
    note = _queued_wait_note(resume_token)
    if note is not None:
        message = RenderedMessage(
            text=f"{message.text}\n\n{note}",
            extra=message.extra,
        )
    reply_ref = MessageRef(
        channel_id=chat_id,
        message_id=user_msg_id,
        thread_id=thread_id,
    )
    return await cfg.exec_cfg.transport.send(
        channel_id=chat_id,
        message=message,
        options=SendOptions(reply_to=reply_ref, notify=False, thread_id=thread_id),
    )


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
    running_task,
    chat_id: int,
    user_msg_id: int,
    thread_id: int | None,
    session_key: tuple[int, int | None] | None,
    text: str,
) -> None:
    reply = partial(
        send_plain,
        cfg.exec_cfg.transport,
        chat_id=chat_id,
        user_msg_id=user_msg_id,
        thread_id=thread_id,
    )
    resume = await _wait_for_resume(running_task)
    if resume is None:
        await reply(
            text="resume token not ready yet; try replying to the final message.",
            notify=False,
        )
        return
    # #835: a human reply to a running cron/webhook turn (its progress or a
    # wake-turn message) is the human's turn, not the trigger's — drop the
    # trigger-only fields so it resolves attended with the chat's options.
    context = attended_context(running_task.context)
    if context is not running_task.context:
        logger.info(
            "trigger.reply_context_attended",
            chat_id=chat_id,
            user_msg_id=user_msg_id,
            trigger_source=running_task.context.trigger_source,
        )
    progress_ref = await _send_queued_progress(
        cfg,
        chat_id=chat_id,
        user_msg_id=user_msg_id,
        thread_id=thread_id,
        resume_token=resume,
        context=context,
    )
    await enqueue(
        chat_id,
        user_msg_id,
        text,
        resume,
        context,
        thread_id,
        session_key,
        progress_ref,
    )


async def _notify_drain_start(
    transport: object,
    running_tasks: Mapping[MessageRef, object],
) -> None:
    """Send a draining notice to each unique chat/topic with active runs.

    #665: routed via ``SendOptions(thread_id=…)`` and de-duplicated by
    ``(channel_id, thread_id)`` — a bare channel send lands in a forum
    supergroup's General topic, invisible to the topic that owns the run.
    """
    from ..transport import RenderedMessage, SendOptions

    msg = RenderedMessage(
        text="\U0001f504 Restarting \N{EM DASH} waiting for your run to finish\N{HORIZONTAL ELLIPSIS}",
        extra={},
    )
    notified: set[tuple[int | str, object]] = set()
    for ref in list(running_tasks):
        target = (ref.channel_id, ref.thread_id)
        if target not in notified:
            notified.add(target)
            try:
                await transport.send(  # type: ignore[attr-defined]
                    channel_id=ref.channel_id,
                    message=msg,
                    options=SendOptions(thread_id=ref.thread_id),
                )
            except Exception:  # noqa: BLE001
                logger.debug(
                    "shutdown.drain_notify_failed",
                    channel_id=ref.channel_id,
                    thread_id=ref.thread_id,
                )


async def _notify_drain_timeout(
    transport: object,
    running_tasks: Mapping[MessageRef, object],
    remaining: int,
) -> None:
    """Send a timeout notice to each unique chat/topic still running after
    drain. Same #665 thread routing + dedupe as ``_notify_drain_start``.

    #1159: the hint names each chat's own engine (the run's session engine,
    else the engine it was started on), or none when neither is known —
    never a hardcoded ``/claude`` in a Codex or Pi chat. #1515: a chat whose
    runs were all crons/webhooks is told the run won't be retried instead.
    """
    from ..transport import RenderedMessage, SendOptions

    def _message(engine: str | None, trigger_hint: str | None) -> RenderedMessage:
        restart = f" or starting /{engine}." if engine else "."
        hint = trigger_hint or (
            "Untether was restarted. Your session is saved"
            f" \N{EM DASH} resume by sending a new message{restart}"
        )
        return RenderedMessage(
            text=(
                f"\N{WARNING SIGN} Restart timed out \N{EM DASH}"
                f" {remaining} run(s) interrupted."
                f"\n\n\N{ELECTRIC LIGHT BULB} {hint}"
            ),
            extra={},
        )

    engines: dict[tuple[int | str, object], str] = {}
    # #1515: a chat/topic whose interrupted runs are all crons/webhooks gets
    # the trigger wording; one human run there keeps the resume hint.
    trigger_hints: dict[tuple[int | str, object], str | None] = {}
    for ref, task in list(running_tasks.items()):
        target = (ref.channel_id, ref.thread_id)
        resume = getattr(task, "resume", None)
        engine = getattr(resume, "engine", None) or getattr(task, "engine", None)
        if isinstance(engine, str) and engine:
            engines.setdefault(target, engine)
        context = getattr(task, "context", None)
        hint = _trigger_restart_hint(getattr(context, "trigger_source", None))
        if hint is None:
            trigger_hints[target] = None
        else:
            trigger_hints.setdefault(target, hint)
    notified: set[tuple[int | str, object]] = set()
    for ref in list(running_tasks):
        target = (ref.channel_id, ref.thread_id)
        if target not in notified:
            notified.add(target)
            msg = _message(engines.get(target), trigger_hints.get(target))
            try:
                await transport.send(  # type: ignore[attr-defined]
                    channel_id=ref.channel_id,
                    message=msg,
                    options=SendOptions(thread_id=ref.thread_id),
                )
            except Exception:  # noqa: BLE001
                logger.debug(
                    "shutdown.timeout_notify_failed",
                    channel_id=ref.channel_id,
                    thread_id=ref.thread_id,
                )


async def run_main_loop(
    cfg: TelegramBridgeConfig,
    poller: Callable[
        [TelegramBridgeConfig], AsyncIterator[TelegramIncomingUpdate]
    ] = poll_updates,
    *,
    watch_config: bool | None = None,
    default_engine_override: str | None = None,
    transport_id: str | None = None,
    transport_config: TelegramTransportSettings | None = None,
    sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
) -> None:
    state = TelegramLoopState(
        running_tasks={},
        pending_prompts={},
        media_groups={},
        command_ids={
            command_id.lower()
            for command_id in list_command_ids(allowlist=cfg.runtime.allowlist)
        },
        reserved_commands=get_reserved_commands(cfg.runtime),
        reserved_chat_commands=set(RESERVED_CHAT_COMMANDS),
        transport_snapshot=(
            transport_config.model_dump() if transport_config is not None else None
        ),
        topic_store=None,
        chat_session_store=None,
        chat_prefs=None,
        resolved_topics_scope=None,
        topics_chat_ids=frozenset(),
        bot_username=None,
        forward_coalesce_s=max(0.0, float(cfg.forward_coalesce_s)),
        media_group_debounce_s=max(0.0, float(cfg.media_group_debounce_s)),
        transport_id=transport_id,
        seen_update_ids=set(),
        seen_update_order=deque(),
        seen_message_keys=set(),
        seen_messages_order=deque(),
        triggers_enabled=bool(cfg.trigger_config and cfg.trigger_config.get("enabled")),
    )

    def refresh_topics_scope() -> None:
        if cfg.topics.enabled:
            (
                state.resolved_topics_scope,
                state.topics_chat_ids,
            ) = _resolve_topics_scope(cfg)
        else:
            state.resolved_topics_scope = None
            state.topics_chat_ids = frozenset()

    def refresh_commands() -> None:
        allowlist = cfg.runtime.allowlist
        state.command_ids = {
            command_id.lower() for command_id in list_command_ids(allowlist=allowlist)
        }
        state.reserved_commands = get_reserved_commands(cfg.runtime)

    import signal as _signal

    from ..shutdown import (
        get_shutdown_origin_chat_id,
        is_shutting_down,
        request_shutdown,
        reset_shutdown,
        scan_self_restart_evidence,
        select_drain_timeout,
    )

    _prev_sigterm = _signal.getsignal(_signal.SIGTERM)
    _prev_sigint = _signal.getsignal(_signal.SIGINT)

    # #1381: a quarantined state file DMs the admins; held until the task
    # group below exists (a store can be read during startup).
    notice_tg: TaskGroup | None = None
    pending_quarantines: list[tuple[Path, Path]] = []

    def _on_state_quarantined(path: Path, backup: Path) -> None:
        if notice_tg is None:
            pending_quarantines.append((path, backup))
            return
        notice_tg.start_soon(
            _notify_trigger_config_problem,
            cfg,
            format_state_quarantined_notice(path, backup),
        )

    try:
        config_path = cfg.runtime.config_path
        if config_path is not None:
            from ..runner_bridge import set_progress_persistence_path
            from .progress_persistence import resolve_progress_path

            set_progress_persistence_path(resolve_progress_path(config_path))
            # #1207: finals a previous run couldn't send go out once polling works.
            pending_finals = getattr(cfg.exec_cfg.transport, "pending_finals", None)
            if isinstance(pending_finals, PendingFinals):
                pending_finals.attach(resolve_pending_finals_path(config_path))

            state.chat_prefs = shared_prefs_store(config_path)
            state.chat_prefs.on_quarantine = _on_state_quarantined
            logger.info(
                "chat_prefs.enabled",
                state_path=str(resolve_prefs_path(config_path)),
            )
            from ..cost_tracker import init_daily_cost
            from ..session_stats import init_stats
            from ..triggers.caps import init_caps
            from ..triggers.history import init_history
            from ..triggers.journal import init_journal

            init_stats(config_path)
            init_history(config_path)
            init_caps(config_path)  # #1568
            init_journal(config_path)  # #1123
            init_daily_cost(config_path)  # #898
        if cfg.session_mode == "chat":
            if config_path is None:
                raise ConfigError(
                    "session_mode=chat but config path is not set; cannot locate state file."
                )
            state.chat_session_store = ChatSessionStore(
                resolve_sessions_path(config_path)
            )
            state.chat_session_store.on_quarantine = _on_state_quarantined
            cleared = await state.chat_session_store.sync_startup_cwd(Path.cwd())
            if cleared:
                logger.info(
                    "chat_sessions.cleared",
                    reason="startup_cwd_changed",
                    cwd=str(Path.cwd()),
                    state_path=str(resolve_sessions_path(config_path)),
                )
            logger.info(
                "chat_sessions.enabled",
                state_path=str(resolve_sessions_path(config_path)),
            )
        if cfg.topics.enabled:
            if config_path is None:
                raise ConfigError(
                    "topics enabled but config path is not set; cannot locate state file."
                )
            state.topic_store = TopicStateStore(resolve_state_path(config_path))
            state.topic_store.on_quarantine = _on_state_quarantined
            await _validate_topics_setup(cfg)
            refresh_topics_scope()
            logger.info(
                "topics.enabled",
                scope=cfg.topics.scope,
                resolved_scope=state.resolved_topics_scope,
                state_path=str(resolve_state_path(config_path)),
            )
        await set_command_menu(cfg)
        try:
            me = await cfg.bot.get_me()
        except Exception as exc:  # noqa: BLE001
            logger.info(
                "listen_mode.bot_username.failed",
                error=str(exc),
                error_type=exc.__class__.__name__,
            )
            me = None
        if me is not None and cfg.bot_id is None:
            cfg.bot_id = me.id  # #1583: configs built without a token
        if me is not None and me.username:
            state.bot_username = me.username.lower()
        else:
            logger.info("listen_mode.bot_username.unavailable")
        # Install graceful shutdown signal handlers

        def _shutdown_handler(signum: int, frame: object) -> None:
            request_shutdown()

        _signal.signal(_signal.SIGTERM, _shutdown_handler)
        _signal.signal(_signal.SIGINT, _shutdown_handler)
        logger.info("signal.handler.installed", signals=["SIGTERM", "SIGINT"])

        # Reset uptime counter so /ping reports time since this start, not
        # since the module was first imported (#234).
        from .commands.ping import reset_uptime

        reset_uptime()

        async with anyio.create_task_group() as tg:
            notice_tg = tg
            for path, backup in pending_quarantines:
                _on_state_quarantined(path, backup)
            pending_quarantines.clear()
            poller_fn: Callable[
                [TelegramBridgeConfig], AsyncIterator[TelegramIncomingUpdate]
            ]
            if poller is poll_updates:
                poller_fn = cast(
                    Callable[
                        [TelegramBridgeConfig], AsyncIterator[TelegramIncomingUpdate]
                    ],
                    partial(poll_updates, sleep=sleep),
                )
            else:
                poller_fn = poller
            config_path = cfg.runtime.config_path
            watch_enabled = bool(watch_config) and config_path is not None

            async def handle_reload(reload: ConfigReload) -> None:
                refresh_commands()
                refresh_topics_scope()
                await set_command_menu(cfg)
                # #547 axis 2 / #548: accumulate the keys that actually
                # changed in this reload so the notice at the end of
                # handle_reload can tell the user (and any agent reading
                # in next-turn context) whether a restart is required.
                _reload_hot_keys: list[str] = []
                _reload_restart_keys: list[str] = []
                _reload_restart_reasons: list[str] = []
                if state.transport_snapshot is not None:
                    new_snapshot = reload.settings.transports.telegram.model_dump()
                    changed = _diff_keys(state.transport_snapshot, new_snapshot)
                    if changed:
                        # rc4 (#286): unfrozen TelegramBridgeConfig allows most
                        # settings to hot-reload. Only a handful still require a
                        # restart — everything else is applied via update_from().
                        # #318: authoritative set lives on the settings model
                        # so /config, docs, and this reload path agree.
                        restart_only = TelegramTransportSettings.RESTART_REQUIRED_FIELDS
                        restart_keys = [k for k in changed if k in restart_only]
                        hot_keys = [k for k in changed if k not in restart_only]
                        _reload_hot_keys.extend(hot_keys)
                        _reload_restart_keys.extend(restart_keys)
                        if restart_keys:
                            logger.warning(
                                "config.reload.transport_config_changed",
                                transport="telegram",
                                keys=restart_keys,
                                restart_required=True,
                            )
                            # #1030: the Telegram warning is the reload
                            # notice sent at the end of this handler.
                        if hot_keys:
                            cfg.update_from(reload.settings.transports.telegram)
                            state.forward_coalesce_s = max(
                                0.0, float(cfg.forward_coalesce_s)
                            )
                            state.media_group_debounce_s = max(
                                0.0, float(cfg.media_group_debounce_s)
                            )
                            logger.info(
                                "config.reload.transport_config_hot_reloaded",
                                transport="telegram",
                                keys=hot_keys,
                            )
                            if {"allowed_user_ids", *_ROLE_ID_KEYS} & set(hot_keys):
                                tg.start_soon(_warn_role_ids_outside_allowlist, cfg)
                            # #679: re-check the voice endpoint when a key
                            # that affects its SSRF verdict changed (log-only,
                            # background; the helper never raises and is a
                            # silent no-op when voice was just disabled).
                            if voice_endpoint_keys_changed(hot_keys):
                                tg.start_soon(
                                    partial(
                                        check_voice_endpoint,
                                        enabled=cfg.voice_transcription,
                                        base_url=cfg.voice_transcription_base_url,
                                        allowlist_entries=tuple(
                                            cfg.voice_transcription_url_allowlist
                                        ),
                                        phase="reload",
                                    )
                                )
                        state.transport_snapshot = new_snapshot
                if (
                    state.transport_id is not None
                    and reload.settings.transport != state.transport_id
                ):
                    logger.warning(
                        "config.reload.transport_changed",
                        old=state.transport_id,
                        new=reload.settings.transport,
                        restart_required=True,
                    )
                    state.transport_id = reload.settings.transport

                # #894: read [triggers] once — for the restart check below
                # (which must land before the reload notice) and for the
                # trigger hot-reload at the end of this handler.
                raw_triggers: object = None
                triggers_read_error: Exception | None = None
                try:
                    from ..config import read_config

                    raw_triggers = read_config(reload.config_path).get("triggers")
                    # #1601: sticky, so a removed webhook's variable stays
                    # withheld while it is still in the environment.
                    from ..triggers.settings import withhold_trigger_secret_envs

                    withhold_trigger_secret_envs(raw_triggers)
                except (ConfigError, ValueError, TypeError, OSError) as exc:
                    triggers_read_error = exc
                triggers_enabled_now = isinstance(raw_triggers, dict) and bool(
                    raw_triggers.get("enabled")
                )
                if triggers_read_error is None:
                    # #894: hot-reload can't start the scheduler/server, so
                    # flag a false→true flip as restart-required (log + the
                    # Telegram reload notice) instead of silently doing
                    # nothing.
                    if _triggers_enable_needs_restart(
                        previous=state.triggers_enabled,
                        current=triggers_enabled_now,
                        running=trigger_manager is not None,
                    ):
                        enable_hint = (
                            "The cron scheduler and webhook server only "
                            "start at startup; restart Untether to run "
                            "the configured triggers."
                        )
                        if state.triggers_init_failed:
                            # #1146: [triggers] failed at start-up, so the
                            # key wasn't touched — name the real reason.
                            logger.warning(
                                "config.reload.restart_required",
                                reason="triggers_init_failed",
                                hint=enable_hint,
                            )
                            _reload_restart_reasons.append(
                                _TRIGGERS_INIT_FAILED_RESTART_REASON
                            )
                        else:
                            logger.warning(
                                "config.reload.restart_required",
                                key="triggers.enabled",
                                hint=enable_hint,
                            )
                            _reload_restart_keys.append("triggers.enabled")
                    state.triggers_enabled = triggers_enabled_now

                # #547 axis 2 / #548: send the affirmative
                # "Hot-reloaded — No restart needed." (or, if any
                # restart-only key was edited, the matching
                # "Restart required" / "Partial reload" message). The
                # headline framing flips the trained-in agent reflex to
                # ``systemctl restart`` after editing config; agents read
                # this message in next-turn context and adapt. #1030: to
                # the admin DMs and the chats with a run in flight, not
                # every project chat (a pending restart still goes wide).
                if _reload_hot_keys or _reload_restart_keys or _reload_restart_reasons:
                    try:
                        await _notify_reload_applied(
                            cfg,
                            path=reload.config_path,
                            hot_keys=_reload_hot_keys,
                            restart_keys=_reload_restart_keys,
                            restart_reasons=_reload_restart_reasons,
                            running_tasks=state.running_tasks,
                        )
                    except Exception:  # noqa: BLE001 — never break reload
                        logger.warning(
                            "config.reload.applied_notify.crashed", exc_info=True
                        )

                await _warn_config_permissions(cfg, state, reload.config_path)

                # --- Hot-reload trigger configuration ---
                from ..triggers.settings import format_trigger_error

                if triggers_read_error is not None:
                    if trigger_manager is not None:
                        reload_error = format_trigger_error(triggers_read_error)
                        logger.warning(
                            "config.reload.triggers_failed",
                            error=reload_error,
                        )
                        await _notify_trigger_block_failure_on_reload(
                            cfg, state, trigger_manager, reload_error
                        )
                elif trigger_manager is not None or triggers_enabled_now:
                    try:
                        from ..triggers.caps import prune_caps
                        from ..triggers.history import prune_history
                        from ..triggers.settings import (
                            log_invalid_triggers,
                            parse_trigger_config_isolated,
                            warn_quiet_hours_without_timezone,
                            warn_short_webhook_secrets,
                            warn_strict_webhook_changes,
                            warn_trigger_chat_fallbacks,
                        )

                        if isinstance(raw_triggers, dict) and triggers_enabled_now:
                            # #1117: a bad entry skips only that trigger.
                            parsed_triggers = parse_trigger_config_isolated(
                                raw_triggers
                            )
                            new_settings = parsed_triggers.settings
                            if trigger_manager is not None:
                                trigger_manager.update(
                                    new_settings,
                                    keep_fired=parsed_triggers.cron_ids,
                                )
                            prune_history(
                                parsed_triggers.cron_ids,
                                [wh.id for wh in new_settings.webhooks],
                            )
                            prune_caps(
                                parsed_triggers.cron_ids, parsed_triggers.webhook_ids
                            )
                            state.trigger_block_error_notified = None
                            log_invalid_triggers(
                                parsed_triggers.invalid, phase="reload"
                            )
                            await _notify_new_invalid_triggers(
                                cfg,
                                state,
                                parsed_triggers.invalid,
                                trigger_manager=trigger_manager,
                                # #1585: the live server's setting counts too.
                                exposed=(
                                    trigger_manager.exposed
                                    if trigger_manager is not None
                                    else new_settings.server.exposed
                                ),
                            )
                            warn_short_webhook_secrets(new_settings)
                            warn_quiet_hours_without_timezone(new_settings)
                            await _notify_strict_webhook_changes(
                                cfg,
                                warn_strict_webhook_changes(
                                    new_settings,
                                    warned=state.trigger_strict_changes_warned,
                                ),
                            )
                            # #894: warn (once) about project-only triggers
                            # that will post to the default chat.
                            warn_trigger_chat_fallbacks(
                                new_settings,
                                default_chat_id=cfg.chat_id,
                                project_chat_id=cfg.runtime.project_chat_id,
                                warned=state.trigger_chat_fallbacks_warned,
                            )
                            # #1142: inherited bypass / risky webhooks.
                            await _audit_trigger_permissions(
                                cfg, state, new_settings, reason="reload"
                            )
                        elif trigger_manager is not None:
                            # Triggers disabled or removed — clear all.
                            trigger_manager.disable()
                            state.trigger_invalid_notified = set()
                            state.trigger_refused_notified = set()
                            state.trigger_block_error_notified = None
                    except (ValueError, TypeError, OSError) as exc:
                        # #1117: secret-free summary, plus a Telegram notice
                        # (the previous triggers — and secrets — stay live).
                        reload_error = format_trigger_error(exc)
                        logger.warning(
                            "config.reload.triggers_failed",
                            error=reload_error,
                        )
                        await _notify_trigger_block_failure_on_reload(
                            cfg, state, trigger_manager, reload_error
                        )

            if watch_enabled and config_path is not None:

                async def run_config_watch() -> None:
                    await watch_config_changes(
                        config_path=config_path,
                        runtime=cfg.runtime,
                        default_engine_override=default_engine_override,
                        on_reload=handle_reload,
                    )

                tg.start_soon(run_config_watch)

            # #679: warn at startup when the configured voice endpoint would be
            # refused by the SSRF guard (e.g. `localhost` or a tailnet host
            # without an allowlist entry) instead of only on the first voice
            # note. Deliberately OUTSIDE the watch_config block so it runs with
            # watch_config = false too; background so DNS never delays startup.
            if cfg.voice_transcription and cfg.voice_transcription_base_url:
                tg.start_soon(
                    partial(
                        check_voice_endpoint,
                        enabled=cfg.voice_transcription,
                        base_url=cfg.voice_transcription_base_url,
                        allowlist_entries=tuple(cfg.voice_transcription_url_allowlist),
                        phase="startup",
                    )
                )

            pending_finals = getattr(cfg.exec_cfg.transport, "pending_finals", None)
            if isinstance(pending_finals, PendingFinals):
                tg.start_soon(pending_finals.run, cfg.bot)

            # Graceful drain-then-exit task
            async def _drain_and_exit() -> None:
                """Wait for shutdown signal, drain active runs, then exit."""
                # Poll the threading.Event since signal handlers can't use anyio
                while not is_shutting_down():
                    await sleep(0.5)

                # Signal systemd that we've entered drain (Deactivating state).
                from .. import sdnotify

                if sdnotify.notify("STOPPING=1"):
                    logger.debug("sdnotify.stopping")

                from ..runner_bridge import (
                    close_idle_live_sessions,
                    unique_running_tasks,
                )

                # #776: live Claude sessions that are only holding between
                # turns are closed gracefully now (the CLI stops their
                # background tasks and exits in seconds) instead of holding
                # the drain for up to their 30 min background hold.
                closed_live = await close_idle_live_sessions(
                    state.running_tasks, "drain"
                )
                if closed_live:
                    logger.info("shutdown.live_sessions_closed", count=closed_live)
                active = len(unique_running_tasks(state.running_tasks))
                pending_at = at_scheduler.active_count()
                # #289: include loop fires in the shutdown summary so ops
                # can see how many were pending at drain time.  Pending
                # loops are persisted to disk; the task-group cancel below
                # cancels their in-flight `_arm_timer` sleeps cleanly.
                from .. import loop_scheduler

                pending_loops = loop_scheduler.active_count()
                logger.info(
                    "shutdown.draining",
                    active_runs=active,
                    pending_at=pending_at,
                    pending_loops=pending_loops,
                )

                if active > 0:
                    # #559/#690: the 10s fast drain needs demonstrated
                    # causality — the sole run initiated this shutdown — not
                    # mere cardinality. Evidence: the /restart origin chat
                    # matches the sole run's chat, or the run's process tree
                    # contains the blocking systemctl/launchctl invocation it
                    # is deadlocked on (#547). An external restart (fleet
                    # rollout, reboot — origin None, no matching descendant)
                    # gets the full grace so a healthy in-flight run isn't
                    # destroyed (#690).
                    origin_chat_id = get_shutdown_origin_chat_id()
                    sole_ref = None
                    sole_task = None
                    if active == 1:
                        sole_ref, sole_task = next(
                            iter(unique_running_tasks(state.running_tasks)),
                            (None, None),
                        )
                    sole_chat = sole_ref.channel_id if sole_ref is not None else None
                    origin_matches = (
                        active == 1
                        and origin_chat_id is not None
                        and origin_chat_id == sole_chat
                    )
                    evidence = "origin_match" if origin_matches else None
                    if active == 1 and evidence is None:
                        sole_pid = getattr(
                            getattr(sole_task, "edits", None), "pid", None
                        )
                        evidence = scan_self_restart_evidence(sole_pid)
                    self_restart = evidence is not None
                    drain_timeout = select_drain_timeout(
                        active, self_restart=self_restart
                    )
                    if active == 1:
                        logger.info(
                            "shutdown.drain.self_restart"
                            if self_restart
                            else "shutdown.drain.external_sole_run",
                            drain_timeout_s=drain_timeout,
                            sole_chat_id=sole_chat,
                            origin_chat_id=origin_chat_id,
                            origin_matches=origin_matches,
                            evidence=evidence,
                        )

                    # Bounded so a hanging transport send can't eat the 30s
                    # margin between DRAIN_TIMEOUT_S and TimeoutStopSec=150.
                    with anyio.move_on_after(10.0):
                        from ..runner_bridge import running_task_is_live_idle

                        # Idle live sessions get their own "closing" notice.
                        await _notify_drain_start(
                            cfg.exec_cfg.transport,
                            {
                                ref: task
                                for ref, task in state.running_tasks.items()
                                if not running_task_is_live_idle(task)
                            },
                        )

                    # Wait for all runs to complete (up to drain timeout).
                    # Pending /at delays that have not yet fired are cancelled
                    # via the task-group cancel below; no need to wait on them.
                    _drain_tick = 0
                    with anyio.move_on_after(drain_timeout):
                        while state.running_tasks:
                            await sleep(1.0)
                            # A run mid-turn at drain start goes idle when its
                            # turn ends — close it then too (review finding).
                            await close_idle_live_sessions(state.running_tasks, "drain")
                            _drain_tick += 1
                            if _drain_tick % 10 == 0:
                                logger.info(
                                    "shutdown.drain.progress",
                                    remaining=len(
                                        unique_running_tasks(state.running_tasks)
                                    ),
                                )

                    remaining = len(unique_running_tasks(state.running_tasks))
                    if remaining > 0:
                        logger.warning(
                            "shutdown.drain_timeout",
                            remaining=remaining,
                            timeout_s=drain_timeout,
                            self_restart=self_restart,
                            evidence=evidence,
                        )
                        with anyio.move_on_after(10.0):
                            await _notify_drain_timeout(
                                cfg.exec_cfg.transport,
                                state.running_tasks,
                                remaining,
                            )

                logger.info("shutdown.exiting")
                tg.cancel_scope.cancel()

            tg.start_soon(_drain_and_exit)

            def wrap_on_thread_known(
                base_cb: Callable[[ResumeToken, anyio.Event], Awaitable[None]] | None,
                topic_key: tuple[int, int] | None,
                chat_session_key: tuple[int, int | None] | None,
                on_saved: Callable[[], None] | None = None,
                *,
                superseded: Callable[[], bool],
            ) -> Callable[[ResumeToken, anyio.Event], Awaitable[None]] | None:
                if base_cb is None and topic_key is None and chat_session_key is None:
                    return None

                async def _wrapped(token: ResumeToken, done: anyio.Event) -> None:
                    try:
                        if base_cb is not None:
                            await base_cb(token, done)
                        if superseded():
                            # #1717: /new cleared the stored session since
                            # this run was asked for: don't put it back.
                            logger.info(
                                "session.save_superseded_by_new",
                                engine=token.engine,
                                session_id=token.value,
                            )
                            return
                        if state.topic_store is not None and topic_key is not None:
                            await state.topic_store.set_session_resume(
                                topic_key[0],
                                topic_key[1],
                                token,
                                context=get_run_context(),
                            )
                        if (
                            state.chat_session_store is not None
                            and chat_session_key is not None
                        ):
                            await state.chat_session_store.set_session_resume(
                                chat_session_key[0],
                                chat_session_key[1],
                                token,
                                context=get_run_context(),
                            )
                    finally:
                        # #1157: the token is known even if saving it
                        # failed — never hold waiters for the whole run.
                        if on_saved is not None:
                            on_saved()

                return _wrapped

            def wrap_on_resume_failed(
                topic_key: tuple[int, int] | None,
                chat_session_key: tuple[int, int | None] | None,
            ) -> Callable[[ResumeToken], Awaitable[bool]] | None:
                if topic_key is None and chat_session_key is None:
                    return None

                async def _wrapped(token: ResumeToken) -> bool:
                    return await _clear_failed_session(
                        token,
                        topic_store=state.topic_store,
                        topic_key=topic_key,
                        chat_session_store=state.chat_session_store,
                        chat_session_key=chat_session_key,
                    )

                return _wrapped

            def modes_now(
                chat_id: int, topic_key: tuple[int, int] | None, engine: EngineId
            ) -> arrival_mode.Modes:
                """The topic's and the chat's own mode, from memory."""
                chat, topics = state.chat_prefs, state.topic_store
                own = whole = None
                if topics is not None and topic_key is not None:
                    own = topics.peek_engine_override(*topic_key, engine)
                if chat is not None:
                    whole = chat.peek_engine_override(chat_id, engine)
                return (
                    own.permission_mode if own is not None else None,
                    whole.permission_mode if whole is not None else None,
                )

            def topic_of(chat_id: int, thread_id: int | None) -> tuple[int, int] | None:
                return (
                    (chat_id, thread_id)
                    if thread_id is not None
                    and _topics_chat_allowed(
                        cfg, chat_id, scope_chat_ids=state.topics_chat_ids
                    )
                    else None
                )

            def mode_now(
                chat_id: int, thread_id: int | None, engine: EngineId
            ) -> str | None:
                topic_key = topic_of(chat_id, thread_id)
                own, whole = modes_now(chat_id, topic_key, engine)
                return own or whole

            def unread(chat_id: int, thread_id: int | None) -> bool:
                """#1962: whether its settings couldn't be read: nobody knows
                what they say, so no plan is approved on them."""
                in_topic = topic_of(chat_id, thread_id) is not None
                stores = (state.chat_prefs, state.topic_store if in_topic else None)
                return any(store is not None and not store.loaded for store in stores)

            def stricter_than_plan_auto(
                chat_id: int, thread_id: int | None, engine: EngineId
            ) -> str | None:
                """#1874: the mode the chat (or topic) is in now, if a plan may
                no longer be approved by itself in it."""
                if settings_barrier.mode_changing(chat_id) or unread(
                    chat_id, thread_id
                ):
                    return arrival_mode.CHANGING  # #1916
                return overrules_plan_auto(
                    engine,
                    mode_now(chat_id, thread_id, engine),
                    _engine_runner(cfg.runtime, engine),
                )

            def stricter_than_turn(
                chat_id: int,
                thread_id: int | None,
                engine: EngineId,
                turn: EngineRunOptions | None,
                message_id: int | None,
            ) -> str | None:
                """#1850: see ``arrival_mode``. An approved plan's run has a mode
                of its own, and its chat is in plan mode as a rule."""
                modes = [mode_now(chat_id, thread_id, engine)]
                if message_id is not None:
                    modes += arrival_mode.arrival_modes(chat_id, message_id, engine)
                return first_stricter(modes, engine, turn)

            def first_stricter(
                modes: list[str | None], engine: EngineId, turn: EngineRunOptions | None
            ) -> str | None:
                runner = _engine_runner(cfg.runtime, engine)
                if turn is not None and turn.trigger_permission_mode is not None:
                    modes = [
                        mode
                        for mode in modes  # or by ``permission_mode`` in the config
                        if real_permission_mode(engine, mode, runner)
                        not in ("plan", "plan-auto")
                    ]
                than = turn.permission_mode if turn is not None else None
                for mode in modes:
                    if stricter_than(engine, mode, than, runner) is not None:
                        return _mode_name(engine, mode)
                return None

            def stricter_than_plan(
                chat_id: int,
                thread_id: int | None,
                engine: EngineId,
                own: str,
                tap: int | None,
            ) -> str | None:
                """#1962: *own* is the mode an approved plan runs in, whatever
                its chat's (plan mode, as a rule). *tap*: only the mode the
                chat was in as it arrived counts (``note_arrival_mode``)."""
                if unread(chat_id, thread_id):
                    return "a mode Untether can't read right now"
                options = EngineRunOptions(
                    permission_mode=own, trigger_permission_mode=own
                )
                if tap is not None and arrival_mode.waiting(chat_id, tap):
                    modes = arrival_mode.arrival_modes(chat_id, tap, engine)
                    return first_stricter(modes, engine, options)
                return stricter_than_turn(chat_id, thread_id, engine, options, None)

            def own_mode_stands(
                context: RunContext | None,
                chat_id: int,
                thread_id: int | None,
                engine: EngineId,
            ) -> RunContext | None:
                """#1922: the answer to a question of an approved plan's run
                loses that run's mode once the chat is switched to a stricter
                one. A trigger's mode and an approved plan's own run keep theirs."""
                if context is None or not is_plan_answer(context):
                    return context
                own = EngineRunOptions(
                    permission_mode=context.permission_mode,
                    trigger_permission_mode=context.permission_mode,
                )
                if stricter_than_turn(chat_id, thread_id, engine, own, None) is None:
                    return context
                return replace(context, permission_mode=None)

            async def mode_at_start(
                chat_id: int,
                thread_id: int | None,
                engine: EngineId,
                options: EngineRunOptions | None,
            ) -> tuple[EngineRunOptions, str] | None:
                """#1915: see ``arrival_mode.check_start``. As for a message that
                waited (#1869): the stricter of the two modes, or plan mode."""
                known = PERMISSION_MODE_ALLOWS.get(engine)
                if known is None:
                    return None
                was = options.permission_mode if options is not None else None
                own = options is not None and options.trigger_permission_mode
                run = get_run_context()
                answer = own and is_plan_answer(run)  # #1922
                if own and not (
                    answer
                    or antigravity_plan.approved_by_itself(
                        run.approved_plan if run is not None else None
                    )
                ):
                    return None  # a trigger's, or a plan's that a person approved
                runner = arrival_mode.RUNNER.get()
                if runner is None:
                    runner = _engine_runner(cfg.runtime, engine)
                strictest = next(mode for mode, allows in known.items() if not allows)
                real = real_permission_mode(engine, was, runner)
                if real == strictest:
                    return None
                settled = await settings_barrier.mode_settled(chat_id)
                if own and not answer:
                    return None  # ``carry_out`` looks at the chat's mode next
                if (
                    answer
                    and settled
                    and own_mode_stands(run, chat_id, thread_id, engine) is run
                ):
                    return None
                if real == "bypassPermissions" and (
                    (options and options.unattended_trigger) or ""
                ).startswith(WEBHOOK_TRIGGER_PREFIX):
                    was = "default"  # #1142: what it runs as
                mode = (
                    held_mode(
                        engine,
                        # It was tapped in plan mode (``_answer_context``).
                        "plan" if answer else was,
                        mode_now(chat_id, thread_id, engine),
                        runner,
                    )
                    if settled
                    else strictest
                )
                if real_permission_mode(engine, mode, runner) == real_permission_mode(
                    engine, was, runner
                ):
                    return None
                logger.info(
                    "run.stricter_mode",
                    chat_id=chat_id,
                    engine=engine,
                    was=was,
                    mode=mode,
                    settled=settled,
                )
                return (
                    replace(
                        options or EngineRunOptions(),
                        permission_mode=mode,
                        trigger_permission_mode=None,
                    ),
                    f"Runs in {_mode_name(engine, mode)}: the permission mode was"
                    " changed while it waited",
                )

            arrival_mode.install_plan_auto_check(
                stricter_than_plan_auto,
                stricter_than_turn,
                mode_at_start,
                stricter_than_plan,
            )

            async def run_job(
                chat_id: int,
                user_msg_id: int,
                text: str,
                resume_token: ResumeToken | None,
                context: RunContext | None,
                thread_id: int | None = None,
                chat_session_key: tuple[int, int | None] | None = None,
                reply_ref: MessageRef | None = None,
                on_thread_known: Callable[[ResumeToken, anyio.Event], Awaitable[None]]
                | None = None,
                engine_override: EngineId | None = None,
                progress_ref: MessageRef | None = None,
                on_session_saved: Callable[[], None] | None = None,
                superseded: Callable[[], bool] | None = None,
                on_spawn: Callable[[bool], None] | None = None,
                save_topic: bool = True,
                stopped: Callable[[], bool] | None = None,
            ) -> None:
                """``on_spawn`` (#1568): see ``handle_message``. ``stopped``
                (#1929): what the run belongs to is over; that was said."""
                # #1717: ``superseded`` — a /new has reached this chat/thread
                # since the message arrived (default: since now).
                if superseded is None:
                    superseded = scheduler.reset_guard(chat_id, thread_id)
                started = False

                async def may_start() -> bool:
                    nonlocal started
                    plan_id = context.approved_plan if context else None
                    if not started and antigravity_plan.approved_by_itself(plan_id):
                        await settings_barrier.mode_settled(chat_id)  # #1916
                    if stopped is not None and stopped():
                        return False
                    if not superseded():
                        if plan_id and not started:
                            from ..utils.antigravity_plan import approval_stands, peek
                            from .commands.antigravity_plan import (
                                hold_for_message,
                                refuse_outdated,
                            )

                            plan = peek(plan_id, chat_id)
                            if plan is not None and "cancelled" in plan.extra:
                                return False  # #1881: /cancel has said so
                            stricter = (  # #1874
                                plan is not None
                                and "auto" in plan.extra
                                and stricter_than_plan_auto(
                                    chat_id, thread_id, plan.engine
                                )
                                is not None
                            )
                            stands = approval_stands(plan_id)  # #1822
                            if stricter or not stands:
                                await refuse_outdated(
                                    cfg.exec_cfg.transport,
                                    plan_id,
                                    chat_id=chat_id,
                                    reply_to=user_msg_id,
                                    thread_id=thread_id,
                                    stricter=stricter and stands,
                                )
                                return False
                            if antigravity_plan.overtaken(plan_id):  # #1925
                                await hold_for_message(cfg.exec_cfg.transport, plan_id)
                                return False
                        started = True
                        return True
                    if not started:  # else a recovery re-entry: already told
                        await _close_dropped_card(
                            cfg,
                            chat_id=chat_id,
                            user_msg_id=user_msg_id,
                            thread_id=thread_id,
                            progress_ref=progress_ref,
                        )
                    return False

                if superseded():
                    logger.info(
                        "prompt.superseded_by_new",
                        chat_id=chat_id,
                        user_msg_id=user_msg_id,
                        resume=resume_token.value if resume_token else None,
                    )
                    await may_start()
                    return
                topic_key = (
                    (chat_id, thread_id)
                    if state.topic_store is not None
                    and thread_id is not None
                    and _topics_chat_allowed(
                        cfg, chat_id, scope_chat_ids=state.topics_chat_ids
                    )
                    else None
                )
                stateful_mode = topic_key is not None or chat_session_key is not None
                show_resume_line = should_show_resume_line(
                    show_resume_line=cfg.show_resume_line,
                    stateful_mode=stateful_mode,
                    context=context,
                )
                engine_for_overrides = (
                    resume_token.engine
                    if resume_token is not None
                    else engine_override
                    if engine_override is not None
                    else cfg.runtime.resolve_engine(
                        engine_override=None,
                        context=context,
                    )
                )
                overrides_thread_id = topic_key[1] if topic_key is not None else None
                run_options = await _resolve_engine_run_options(
                    chat_id,
                    overrides_thread_id,
                    engine_for_overrides,
                    chat_prefs=state.chat_prefs,
                    topic_store=state.topic_store,
                )
                context = own_mode_stands(
                    context, chat_id, thread_id, engine_for_overrides
                )
                run_options = _hold_to_arrival_mode(
                    run_options,
                    chat_id=chat_id,
                    user_msg_id=user_msg_id,
                    engine=engine_for_overrides,
                    context=context,
                    runtime=cfg.runtime,
                )
                # #330 / #743: trigger-level overrides win over the resolved
                # chat/topic preference. Dispatchers populate RunContext from
                # the trigger config; here they are applied to the per-run
                # EngineRunOptions so the runner picks them up.
                run_options = _apply_trigger_overrides(
                    run_options, context, engine=engine_for_overrides
                )
                _note_unattended_approval_risk(
                    context,
                    engine_for_overrides,
                    run_options,
                    lambda: getattr(
                        cfg.runtime.resolve_runner(
                            resume_token=resume_token,
                            engine_override=engine_for_overrides,
                        ).runner,
                        "permission_mode",
                        None,
                    ),
                )
                await run_engine(
                    exec_cfg=cfg.exec_cfg,
                    runtime=cfg.runtime,
                    running_tasks=state.running_tasks,
                    chat_id=chat_id,
                    user_msg_id=user_msg_id,
                    text=text,
                    resume_token=resume_token,
                    context=context,
                    reply_ref=reply_ref,
                    on_thread_known=wrap_on_thread_known(
                        on_thread_known,
                        topic_key if save_topic else None,
                        chat_session_key,
                        on_saved=on_session_saved,
                        superseded=superseded,
                    ),
                    on_resume_failed=wrap_on_resume_failed(topic_key, chat_session_key),
                    # Run the engine the options and the approval audit were
                    # resolved for: a raw ``None`` made resolve_runner fall
                    # back to the global default, so a cron on a Claude
                    # project with no ``engine`` ran on Codex in full auto
                    # (rc15 integration finding).
                    engine_override=(
                        engine_for_overrides if resume_token is None else None
                    ),
                    thread_id=thread_id,
                    show_resume_line=show_resume_line,
                    progress_ref=progress_ref,
                    run_options=run_options,
                    may_start=may_start,
                    on_spawn=on_spawn,
                )
                if engine_for_overrides == "antigravity" and config_hold.unannounced(
                    chat_id=chat_id
                ):
                    # A queued message's held card names the change instead, so
                    # look before and after the time such a card may need.
                    if agy_message_queued(chat_id):
                        return
                    await anyio.sleep(held_jobs.HELD_CARD_GRACE_S)
                    if agy_message_queued(chat_id):
                        return
                    await held_jobs.announce_changes(
                        cfg.exec_cfg.transport,
                        config_hold.unannounced(chat_id=chat_id),
                        chat_id=chat_id,
                        thread_id=thread_id,
                    )

            def agy_message_queued(chat_id: int) -> bool:
                return any(
                    job.resume_token.engine == "antigravity"
                    for job in scheduler.queued_for_chat(chat_id)
                )

            async def trigger_budget_refused(
                chat_id: int,
                context: RunContext,
                engine_override: EngineId | None,
            ) -> bool:
                """#896: refuse a cron/webhook before it is announced (or its
                fetch runs) once the daily budget is spent — same options as
                ``run_job`` resolves for a trigger, so per-chat budget
                overrides apply. The dispatcher sees the refusal, so a
                ``run_once`` cron isn't consumed by a run that never started."""
                from ..budget_gate import daily_gate
                from .budget_notice import skip_if_usage_held, skip_unattended_run

                # #1597: before anything that may raise (the dispatcher allows
                # the run on an exception); fails closed by itself.
                if await _refuse_strict_no_approval_webhook(
                    cfg, chat_id, context, engine_override
                ):
                    return True
                engine = engine_override or cfg.runtime.resolve_engine(
                    engine_override=None, context=context
                )
                run_options = await _resolve_engine_run_options(
                    chat_id,
                    None,
                    engine,
                    chat_prefs=state.chat_prefs,
                    topic_store=state.topic_store,
                )
                run_options = _apply_trigger_overrides(
                    run_options, context, engine=engine
                )
                blocked = daily_gate(run_options)
                if blocked is None:
                    # #1694: or hold it while Claude's usage limit is spent.
                    return await skip_if_usage_held(
                        cfg.exec_cfg.transport,
                        chat_id=chat_id,
                        context=context,
                        engine=engine,
                    )
                await skip_unattended_run(
                    cfg.exec_cfg.transport,
                    chat_id=chat_id,
                    context=context,
                    daily=blocked[0],
                    limit=blocked[1],
                    stage="dispatch",
                )
                return True

            async def run_thread_job(job: ThreadJob) -> None:
                from ..utils.antigravity_plan import run_over
                from .commands.topics import _retire_plan_cards

                plan = job.context.approved_plan if job.context else None
                unused: list[str] = []
                try:
                    await start_thread_job(job)
                finally:
                    if plan is not None:
                        unused = run_over(plan)
                await _retire_plan_cards(cfg, unused)

            async def start_thread_job(job: ThreadJob) -> None:
                from ..utils.antigravity_plan import run_starting

                begun: bool | None = None

                def dropped() -> bool:  # #1948
                    nonlocal begun
                    if begun is None:
                        begun = scheduler.begin(job)
                    return not begun

                arrival_order.SETTLED.set(dropped)
                with run_starting(
                    job.resume_token,
                    cast(int, job.chat_id),
                    cast(int | None, job.thread_id),
                ):
                    try:
                        await run_job(
                            cast(int, job.chat_id),
                            cast(int, job.user_msg_id),
                            job.text,
                            job.resume_token,
                            job.context,
                            cast(int | None, job.thread_id),
                            job.session_key,
                            None,
                            scheduler.note_thread_known,
                            None,
                            job.progress_ref,
                            superseded=job.superseded,
                            save_topic=job.save_topic,
                            stopped=dropped,
                        )
                    finally:
                        dropped()  # it never began

            from ..live_followup import close_outdated_session, inject_live_followup

            async def _job_run_options(job: ThreadJob) -> object:
                # Same resolution as run_job (#776): a live process only
                # takes a follow-up while the chat's options still match.
                job_chat_id = cast(int, job.chat_id)
                job_topic_key = (
                    (job_chat_id, job.thread_id)
                    if state.topic_store is not None
                    and job.thread_id is not None
                    and _topics_chat_allowed(
                        cfg, job_chat_id, scope_chat_ids=state.topics_chat_ids
                    )
                    else None
                )
                options = await _resolve_engine_run_options(
                    job_chat_id,
                    job_topic_key[1] if job_topic_key is not None else None,
                    job.resume_token.engine,
                    chat_prefs=state.chat_prefs,
                    topic_store=state.topic_store,
                )
                context = own_mode_stands(
                    job.context,
                    job_chat_id,
                    cast(int | None, job.thread_id),
                    job.resume_token.engine,
                )
                options = _hold_to_arrival_mode(
                    options,
                    chat_id=job_chat_id,
                    user_msg_id=cast(int, job.user_msg_id),
                    engine=job.resume_token.engine,
                    context=context,
                    runtime=cfg.runtime,
                )
                return _unless_mode_changing(
                    job_chat_id,
                    _apply_trigger_overrides(
                        options, context, engine=job.resume_token.engine, log=False
                    ),
                )

            async def _job_run_cwd(job: ThreadJob) -> Path | None:
                # #996: the directory run_job would spawn in — a live process
                # only takes a follow-up while the chat's context (/ctx,
                # topic binding) still resolves to its spawn cwd. Off the
                # event loop: a branch context looks up its worktree.
                return await anyio.to_thread.run_sync(
                    cfg.runtime.resolve_run_cwd, job.context
                )

            scheduler = ThreadScheduler(
                task_group=tg,
                run_job=run_thread_job,
                inject_job=partial(
                    inject_live_followup,
                    options_for=_job_run_options,
                    cwd_for=_job_run_cwd,
                ),
                hold_job=partial(
                    held_jobs.hold_for_job,
                    cwd_for=_job_run_cwd,
                    running_tasks=state.running_tasks,
                ),
                show_held=partial(held_jobs.show_held, cfg),
            )
            # #965 plan-auto: the bridge queues an auto-approved plan's run.
            from ..utils import antigravity_plan

            antigravity_plan.install_enqueue(
                scheduler.enqueue_resume, cfg.runtime.resolve_run_cwd
            )

            def message_waiting(plan: antigravity_plan.PendingPlan) -> bool:
                """#1822: a message that reached the plan card's chat, or is
                queued for its conversation, hasn't started its run yet. Read
                off the queues themselves, so it can't stick."""
                chat_id = plan.channel_id
                if chat_id is None:
                    return False
                in_topic = topic_filter(chat_id, plan.thread_id)
                return (
                    arrival_order.message_waiting(chat_id, in_topic)
                    or any(
                        p.msg.chat_id == chat_id
                        and (in_topic is None or in_topic(p.msg.thread_id))
                        for p in state.pending_prompts.values()
                    )
                    or scheduler.has_unstarted(
                        ResumeToken(engine=plan.engine, value=plan.conversation_id)
                    )
                    # A /continue may resume it: which one isn't known yet.
                    or any(
                        job.resume_token.is_continue
                        and job.resume_token.engine == plan.engine
                        for job in scheduler.queued_for_chat(
                            chat_id, thread_filter=in_topic
                        )
                    )
                )

            antigravity_plan.install_message_waiting(
                message_waiting, scheduler.has_unstarted
            )

            # --- /at one-shot delayed runs (#288) ---
            from . import at_scheduler

            at_scheduler.install(
                tg,
                run_job,
                cfg.exec_cfg.transport,
                cfg.chat_id,
            )

            # --- /loop and ScheduleWakeup observation (#289) ---
            from .. import loop_scheduler

            loop_state_path = None
            config_path_for_loops = cfg.runtime.config_path
            if config_path_for_loops is not None:
                loop_state_path = config_path_for_loops.with_name(
                    loop_scheduler.STATE_FILENAME
                )

            def _is_chat_busy(chat_id_in: int) -> bool:
                """Drop a loop fire if the chat already has a run in flight
                — mirrors upstream's "no catch-up" semantic."""
                from ..runner_bridge import running_task_is_live_idle

                for ref, task in state.running_tasks.items():
                    # #776: a live session idling between turns isn't busy.
                    if getattr(
                        ref, "channel_id", None
                    ) == chat_id_in and not running_task_is_live_idle(task):
                        return True
                return False

            async def _loop_context(
                chat_id: int, thread_id: int | None
            ) -> RunContext | None:
                """#1909: where a plain message there would run."""
                _, ambient_context = await resolve_ambient_context(
                    chat_id, callback_topic_key(chat_id, thread_id)
                )
                return cfg.runtime.resolve_message(
                    text="",
                    reply_text=None,
                    ambient_context=ambient_context,
                    chat_id=chat_id,
                ).context

            trigger_manager: TriggerManager | None = None
            loop_scheduler.install(
                tg,
                run_job,
                cfg.exec_cfg.transport,
                cfg.chat_id,
                state_path=loop_state_path,
                is_chat_busy=_is_chat_busy,
                default_timezone=lambda: trigger_manager.default_timezone
                if trigger_manager
                else None,
                resolve_context=_loop_context,
            )

            # #1219: a readable config holding a secret, or a readable backup.
            tg.start_soon(
                partial(_warn_config_permissions, cfg, state, cfg.runtime.config_path)
            )

            # --- Trigger system (webhooks + cron) ---
            # #1601: before any engine runs, whatever [triggers] enabled says.
            from ..triggers.settings import withhold_trigger_secret_envs

            withhold_trigger_secret_envs(cfg.trigger_config)
            if cfg.trigger_config and cfg.trigger_config.get("enabled"):
                from ..config_reload_notification import (
                    format_invalid_triggers_notice,
                    format_trigger_block_failure_notice,
                    format_webhook_server_refused_notice,
                )
                from ..triggers.cron import run_cron_scheduler
                from ..triggers.dispatcher import TriggerDispatcher
                from ..triggers.manager import TriggerManager
                from ..triggers.server import run_webhook_server
                from ..triggers.settings import (
                    format_trigger_error,
                    log_invalid_triggers,
                    parse_trigger_config_isolated,
                    warn_quiet_hours_without_timezone,
                    warn_short_webhook_secrets,
                    warn_strict_webhook_changes,
                    warn_trigger_chat_fallbacks,
                )

                try:
                    # #1117: a bad cron/webhook entry skips only that trigger.
                    parsed_triggers = parse_trigger_config_isolated(cfg.trigger_config)
                    trigger_settings = parsed_triggers.settings
                    log_invalid_triggers(parsed_triggers.invalid, phase="startup")
                    state.trigger_invalid_notified = set(parsed_triggers.invalid)
                    warn_short_webhook_secrets(trigger_settings)
                    warn_quiet_hours_without_timezone(trigger_settings)
                    # #1118: compat webhooks that strict defaults would change.
                    tg.start_soon(
                        partial(
                            _notify_strict_webhook_changes,
                            cfg,
                            warn_strict_webhook_changes(
                                trigger_settings,
                                warned=state.trigger_strict_changes_warned,
                            ),
                        )
                    )
                    # #894: a project-only trigger posts to the default chat,
                    # not the project's — warn once so it isn't a surprise.
                    warn_trigger_chat_fallbacks(
                        trigger_settings,
                        default_chat_id=cfg.chat_id,
                        project_chat_id=cfg.runtime.project_chat_id,
                        warned=state.trigger_chat_fallbacks_warned,
                    )
                    # #1142: crons inheriting a bypass mode, and agent_run
                    # webhooks with no project or risky pre-approved tools.
                    # A task, not an await: it reads chat prefs, and startup
                    # must not yield before the trigger manager exists.
                    tg.start_soon(
                        partial(
                            _audit_trigger_permissions,
                            cfg,
                            state,
                            trigger_settings,
                            reason="startup",
                        )
                    )
                    # #317: pass config_path so the manager can load/save
                    # the run_once fired-state alongside untether.toml.
                    trigger_manager = TriggerManager(
                        trigger_settings,
                        config_path=cfg.runtime.config_path,
                        keep_fired=parsed_triggers.cron_ids,
                    )
                    # #1123: forget last-fired entries of removed triggers.
                    from ..triggers.caps import prune_caps
                    from ..triggers.history import prune_history

                    prune_history(
                        parsed_triggers.cron_ids,
                        [wh.id for wh in trigger_settings.webhooks],
                    )
                    prune_caps(parsed_triggers.cron_ids, parsed_triggers.webhook_ids)
                    # rc4 (#271): expose trigger_manager to commands via cfg so
                    # /ping and /config can render per-chat trigger indicators.
                    cfg.trigger_manager = trigger_manager
                    # #1146: an auth="none" webhook refused here keeps the
                    # whole webhook server down (run_webhook_server applies
                    # the same check), so say that, not "started normally".
                    refused = trigger_manager.refused_webhook_ids
                    state.trigger_refused_notified = set(refused)
                    state.webhook_server_refused = bool(refused)
                    startup_notice: str | None = None
                    if refused:
                        startup_notice = format_webhook_server_refused_notice(
                            refused,
                            exposed=trigger_settings.server.exposed,
                            invalid=parsed_triggers.invalid,
                        )
                    elif parsed_triggers.invalid:
                        startup_notice = format_invalid_triggers_notice(
                            parsed_triggers.invalid, phase="startup"
                        )
                    if startup_notice is not None:
                        tg.start_soon(
                            partial(_notify_trigger_config_problem, cfg, startup_notice)
                        )
                    trigger_dispatcher = TriggerDispatcher(
                        run_job=run_job,
                        transport=cfg.exec_cfg.transport,
                        default_chat_id=cfg.chat_id,
                        task_group=tg,
                        budget_check=trigger_budget_refused,
                        cap_notice=partial(_notify_trigger_cap, cfg),
                    )
                    # Always start the cron scheduler — it idles when the
                    # cron list is empty and picks up new crons on reload.
                    tg.start_soon(
                        run_cron_scheduler, trigger_manager, trigger_dispatcher
                    )
                    if trigger_settings.webhooks or trigger_settings.server:
                        tg.start_soon(
                            run_webhook_server,
                            trigger_settings,
                            trigger_dispatcher,
                            trigger_manager,
                        )
                    # #601: report BOTH counts. ``crons`` previously counted
                    # raw ``[[triggers.crons]]`` TOML entries while the
                    # manager/scheduler logs count active crons (raw minus
                    # run_once entries already spent per the persisted
                    # fired-state), which read as "3 crons failed to load"
                    # during triage. ``crons`` now matches the manager;
                    # ``crons_configured`` preserves the raw entry count.
                    logger.info(
                        "triggers.enabled",
                        webhooks=len(trigger_settings.webhooks),
                        crons=len(trigger_manager.crons),
                        crons_configured=len(trigger_settings.crons),
                    )
                except (ValueError, TypeError, OSError) as exc:
                    # #1117: secret-free summary (no pydantic input repr) —
                    # the issue-watcher copies ``error`` into GitHub issues.
                    init_error = format_trigger_error(exc)
                    logger.error(
                        "triggers.init_failed",
                        error=init_error,
                        error_type=exc.__class__.__name__,
                    )
                    state.trigger_block_error_notified = init_error
                    tg.start_soon(
                        partial(
                            _notify_trigger_config_problem,
                            cfg,
                            format_trigger_block_failure_notice(
                                init_error, phase="startup", running=False
                            ),
                        )
                    )
                    # #894: nothing is running, so treat triggers as off —
                    # a reload that fixes the TOML is then flagged
                    # restart-required (#1146: naming this failure, not
                    # ``triggers.enabled``).
                    state.triggers_enabled = False
                    state.triggers_init_failed = True

            def resolve_topic_key(
                msg: TelegramIncomingMessage,
            ) -> tuple[int, int] | None:
                if state.topic_store is None:
                    return None
                return _topic_key(msg, cfg, scope_chat_ids=state.topics_chat_ids)

            def _build_upload_prompt(base: str, annotation: str) -> str:
                if base and base.strip():
                    return f"{base}\n\n{annotation}"
                return annotation

            async def resolve_prompt_message(
                msg: TelegramIncomingMessage,
                text: str,
                ambient_context: RunContext | None,
                *,
                settings_pending: bool = False,
                sent_in: _SentIn | None = None,
            ) -> ResolvedMessage | None:
                """*sent_in*: an album's, whose settings are in by now."""
                reply = make_reply(cfg, msg)
                topic_key = resolve_topic_key(msg)
                if settings_pending:
                    # #1804: an upload joins the line for its run only once
                    # it's saved: /new and /cancel reach this wait too.
                    sent_in = _SentIn()
                    note_sent_in_soon(msg, sent_in)
                    dropped, ambient_context = await settled_in_line(msg, sent_in)
                    if dropped:
                        return None
                if sent_in is None:
                    sent_in = _SentIn(ambient_context)
                    await note_sent_engine(msg, sent_in)
                try:
                    resolved = cfg.runtime.resolve_message(
                        text=text,
                        reply_text=msg.routing_reply_text,
                        ambient_context=ambient_context,
                        chat_id=msg.chat_id,
                    )
                except DirectiveError as exc:
                    await reply(text=error_reply(exc, DIRECTIVE_NEXT_STEP))
                    return None
                resolved = _route_to_plan(msg, resolved)
                chat_project = (
                    _topics_chat_project(cfg, msg.chat_id)
                    if cfg.topics.enabled
                    else None
                )
                _, ok = await ensure_topic_context(
                    msg=msg,
                    resolved=resolved,
                    ambient_context=ambient_context,
                    topic_key=topic_key,
                    chat_project=chat_project,
                    reply=reply,
                )
                if not ok:
                    return None
                # #1960: not one chosen while the files are being saved.
                return replace(
                    resolved,
                    engine_override=resolved.engine_override
                    or cfg.runtime.resolve_engine(
                        engine_override=sent_in.engine, context=resolved.context
                    ),
                )

            async def note_sent_engine(
                msg: TelegramIncomingMessage, sent_in: _SentIn
            ) -> None:
                defaults = await resolve_engine_defaults(
                    explicit_engine=None,
                    context=None,
                    chat_id=msg.chat_id,
                    topic_key=resolve_topic_key(msg),
                )
                sent_in.engine = defaults.topic_default or defaults.chat_default

            async def note_sent_in(
                msg: TelegramIncomingMessage,
                sent_in: _SentIn,
                noted: Callable[[], None] = lambda: None,
            ) -> None:
                """#1960: after the settings sent before *msg*."""
                try:
                    if await settings_barrier.wait_before(
                        msg.chat_id, msg.message_id, waiter="upload"
                    ):
                        _, sent_in.context = await resolve_ambient_context(
                            msg.chat_id, resolve_topic_key(msg)
                        )
                        read = not unread(msg.chat_id, msg.thread_id)
                        await note_sent_engine(msg, sent_in)
                        sent_in.known = read and not unread(msg.chat_id, msg.thread_id)
                except Exception:  # its sender is told; it would end the loop
                    logger.exception("upload.settings_unknown", chat_id=msg.chat_id)
                finally:
                    sent_in.looked.set()
                    noted()

            def note_sent_in_soon(
                msg: TelegramIncomingMessage, sent_in: _SentIn
            ) -> None:
                """Off the update loop. The settings sent after *msg* wait for it."""
                noted = settings_barrier.announce(msg.chat_id, msg.message_id)
                tg.start_soon(note_sent_in, msg, sent_in, noted)

            async def resolve_engine_defaults(
                *,
                explicit_engine: EngineId | None,
                context: RunContext | None,
                chat_id: int,
                topic_key: tuple[int, int] | None,
            ):
                return await resolve_engine_for_message(
                    runtime=cfg.runtime,
                    context=context,
                    explicit_engine=explicit_engine,
                    chat_id=chat_id,
                    topic_key=topic_key,
                    topic_store=state.topic_store,
                    chat_prefs=state.chat_prefs,
                )

            async def ensure_topic_context(
                *,
                msg: TelegramIncomingMessage,
                resolved: ResolvedMessage,
                ambient_context: RunContext | None,
                topic_key: tuple[int, int] | None,
                chat_project: str | None,
                reply: Callable[..., Awaitable[None]],
                decided: Callable[[bool], None] | None = None,
            ) -> tuple[RunContext | None, bool]:
                effective_context = ambient_context
                if (
                    state.topic_store is not None
                    and topic_key is not None
                    and resolved.context is not None
                    and resolved.context_source == "directives"
                ):
                    await _maybe_update_topic_context(
                        cfg=cfg,
                        msg=msg,
                        topic_store=state.topic_store,
                        topic_key=topic_key,
                        context=resolved.context,
                        context_source=resolved.context_source,
                        decided=decided,
                    )
                    effective_context = resolved.context
                if (
                    state.topic_store is not None
                    and topic_key is not None
                    and effective_context is None
                    and resolved.context_source not in {"directives", "reply_ctx"}
                ):
                    await reply(
                        text="this topic isn't bound to a project yet.\n"
                        f"{_usage_ctx_set(chat_project=chat_project)} or "
                        f"{_usage_topic(chat_project=chat_project)}",
                    )
                    return effective_context, False
                return effective_context, True

            resume_resolver = ResumeResolver(
                cfg=cfg,
                task_group=tg,
                running_tasks=state.running_tasks,
                enqueue_resume=scheduler.enqueue_resume,
                topic_store=state.topic_store,
                chat_session_store=state.chat_session_store,
            )

            async def dispatch_prompt_run(
                *,
                ticket: arrival_order.Ticket,
                route: first_start.Route | None = None,
                **kwargs: Any,
            ) -> None:
                # #1157: the prompt counts as routed toward the first-start
                # wait from here (or from its caller's earlier route), before
                # any await, so a /new or /cancel that drops the first start
                # while it is still on its way drops it too.
                # #1164: ``ticket`` keeps it in arrival order.
                route = route if route is not None else first_start.route()
                try:
                    await _dispatch_prompt_run(route=route, ticket=ticket, **kwargs)
                finally:
                    arrival_order.done(ticket)
                    first_start.close_route(route)

            async def _dispatch_prompt_run(
                *,
                route: first_start.Route,
                ticket: arrival_order.Ticket,
                msg: TelegramIncomingMessage,
                prompt_text: str,
                resolved: ResolvedMessage,
                topic_key: tuple[int, int] | None,
                chat_session_key: tuple[int, int | None] | None,
                reply_ref: MessageRef | None,
                reply_id: int | None,
                steerable: bool = False,
                followup_override: str | None = None,
                released_card: MessageRef | None = None,
                released: Callable[[], bool] | None = None,
            ) -> None:
                """``released`` (#1839): the message comes back from its hold
                (``FreshStart``) with its card; this is its ``superseded``."""
                # #1164: everything from here until the prompt has its place
                # (queued, waiting on the first start, steered or started)
                # awaits — the steer notice and the queued card are Telegram
                # sends — so it runs one prompt at a time, in arrival order.
                chat_id = msg.chat_id
                user_msg_id = msg.message_id
                # #1717: before the first await, so a /new that lands while
                # this is on its way to the queue still drops it.
                superseded = released or scheduler.reset_guard(chat_id, msg.thread_id)

                async def say_dropped(command: str) -> None:
                    if released_card is None:
                        text = dropped_notice(1, command=command)
                        await make_reply(cfg, msg)(text=text)
                        return
                    await _close_dropped_card(
                        cfg,
                        chat_id=chat_id,
                        user_msg_id=user_msg_id,
                        thread_id=msg.thread_id,
                        progress_ref=released_card,
                        command=command,
                    )

                await arrival_order.wait_turn(ticket)
                # #1265: a settings command sent just before this prompt
                # (e.g. /planmode) lands first.
                if await settings_late(msg, ticket):
                    return
                dropped_in_line = ticket.dropped_by
                if resolved.leaves_chat_context and chat_session_key is not None:
                    # #1269: `/<other-project> …` in chat session mode runs
                    # fresh and leaves the chat's own session alone; a reply
                    # to its final (resume line) carries on there.
                    logger.info(
                        "session.chat_context_left",
                        chat_id=chat_id,
                        project=resolved.context.project if resolved.context else None,
                    )
                    chat_session_key = None
                if dropped_in_line is not None:
                    # /cancel or /new while it waited behind an earlier
                    # prompt: no queued card or first-start wait had it yet.
                    await say_dropped(dropped_in_line)
                    return
                ticket.stoppable = False  # it may be steered from here

                def start_released(card: MessageRef | None) -> None:
                    """Its hold is over (in the order the messages came): on
                    from here, with whatever conversation there is by now."""
                    tg.start_soon(
                        partial(
                            dispatch_prompt_run,
                            ticket=arrival_order.take(
                                _arrival_scope(msg, chat_session_key, topic_key)
                            ),
                            # Whoever released it has been told.
                            msg=replace(msg, received_at=time.monotonic()),
                            prompt_text=original_prompt,
                            resolved=resolved,
                            topic_key=topic_key,
                            chat_session_key=chat_session_key,
                            reply_ref=reply_ref,
                            reply_id=reply_id,
                            released_card=card,
                            released=superseded,
                        )
                    )

                original_prompt = prompt_text
                context = resolved.context
                reply_quote_text = msg.reply_quote_text
                reply_reference_text = (
                    msg.reply_reference_text
                    if msg.reply_reference_text is not None
                    else msg.reply_to_text
                )
                if _reply_targets_running_progress(
                    state.running_tasks, chat_id, reply_id
                ):
                    # #904: no progress render as reply context.
                    reply_quote_text = reply_reference_text = None
                engine_resolution = await resolve_engine_defaults(
                    explicit_engine=resolved.engine_override,
                    context=context,
                    chat_id=chat_id,
                    topic_key=topic_key,
                )
                engine_override = engine_resolution.engine
                tg.start_soon(
                    stop_outdated_work,
                    msg,
                    resolved,
                    engine_override,
                    topic_key,
                    chat_session_key,
                    reply_id,
                )
                if steerable and await _try_steer(
                    msg=msg,
                    prompt_text=append_reply_context(
                        prompt_text,
                        selected_quote=reply_quote_text,
                        reply_text=strip_reply_routing_lines(
                            reply_reference_text,
                            is_resume_line=cfg.runtime.is_resume_line,
                        ),
                    ),
                    resolved=resolved,
                    engine=engine_override,
                    topic_key=topic_key,
                    chat_session_key=chat_session_key,
                    reply_id=reply_id,
                    followup_override=followup_override,
                    handled=partial(arrival_order.done, ticket),
                ):
                    arrival_mode.started(chat_id, user_msg_id)
                    return
                resume_decision = await resume_resolver.resolve(
                    resume_token=resolved.resume_token,
                    reply_id=reply_id,
                    chat_id=chat_id,
                    user_msg_id=user_msg_id,
                    thread_id=msg.thread_id,
                    chat_session_key=chat_session_key,
                    topic_key=topic_key,
                    engine_for_session=engine_resolution.engine,
                    prompt_text=prompt_text,
                    reply_quote_text=reply_quote_text,
                    reply_reference_text=reply_reference_text,
                    superseded=superseded,
                    received_at=msg.received_at,
                    context=context,
                )
                if resume_decision.handled_by_running_task:
                    return
                resume_token = resume_decision.resume_token
                prompt_text = append_reply_context(
                    prompt_text,
                    selected_quote=reply_quote_text,
                    reply_text=strip_reply_routing_lines(
                        reply_reference_text,
                        is_resume_line=cfg.runtime.is_resume_line,
                    ),
                )
                start_key = first_start.first_start_key(
                    topic_key,
                    chat_session_key,
                    session_slot(engine_resolution.engine, context),
                )
                # #1887: a /continue waits too, or two runs start side by side;
                # it keeps its own token.
                continuing = resume_token is not None and resume_token.is_continue
                while (resume_token is None or continuing) and start_key is not None:
                    # #1157: no check-then-register gap — nothing awaits
                    # between the stored-session lookup and this.
                    first = first_start.get(start_key)
                    if first is None:
                        dropped_by = first_start.dropped_since(route, start_key)
                        if dropped_by is not None:
                            # It was on its way here (e.g. sending its steer
                            # fallback notice) when /cancel or /new dropped
                            # the first start it would have waited on.
                            logger.info(
                                "prompt.first_start_dropped",
                                chat_id=chat_id,
                                user_msg_id=user_msg_id,
                                command=dropped_by,
                                dropped=1,
                                in_flight=True,
                            )
                            await say_dropped(dropped_by)
                            return
                        break
                    logger.info(
                        "prompt.waiting_first_start",
                        chat_id=chat_id,
                        user_msg_id=user_msg_id,
                        engine=engine_resolution.engine,
                    )
                    first.waiting += 1
                    try:
                        await first.settled.wait()
                    finally:
                        first.waiting -= 1
                    if first.dropped_by is not None:
                        # /cancel or /new stopped the run it waited for.
                        await say_dropped(first.dropped_by)
                        return
                    if continuing:
                        continue
                    resume_token = first.resume
                    if resume_token is None:
                        # It ended without a session: look again, then
                        # start one ourselves unless another waiter did.
                        resume_token = await resume_resolver.stored_token(
                            chat_session_key=chat_session_key,
                            topic_key=topic_key,
                            engine_for_session=engine_resolution.engine,
                            context=context,
                        )
                ticket.stoppable = True  # a dropped one never runs now
                if ticket.dropped_by is not None:
                    # #1727: /cancel while it was on its way here.
                    await say_dropped(ticket.dropped_by)
                    return
                # Past the wait: the scheduler / a registered first start
                # covers this message from here.
                first_start.close_route(route)
                fresh: FreshStart | None = None
                if (
                    resume_token is None
                    and engine_resolution.engine == "antigravity"
                    and released is None
                ):
                    # #1839: a new conversation is held for a changed config
                    # too, and so are the messages after it in its project.
                    scope = _arrival_scope(msg, chat_session_key, topic_key)
                    where = (context.project, context.branch) if context else None
                    fresh_key = f"fresh:antigravity:{scope}:{where}"
                    if scheduler.is_waiting(fresh_key) or held_jobs.may_hold(
                        state.running_tasks, msg.received_at
                    ):
                        fresh = FreshStart(fresh_key, start_released)
                if resume_token is None and fresh is None:
                    if start_key is None:
                        arrival_order.done(ticket)
                        await run_job(
                            chat_id,
                            user_msg_id,
                            prompt_text,
                            None,
                            context,
                            msg.thread_id,
                            chat_session_key,
                            reply_ref,
                            scheduler.note_thread_known,
                            engine_override,
                            released_card,
                            superseded=superseded,
                        )
                        return
                    key = start_key
                    starting = first_start.register(
                        key, chat_id=chat_id, thread_id=msg.thread_id
                    )

                    # Later prompts now wait on this start: let them go.
                    arrival_order.done(ticket)

                    def settle() -> None:
                        first_start.release(key, starting)

                    async def note_first_known(
                        token: ResumeToken, done: anyio.Event
                    ) -> None:
                        recovered = starting.resume is not None
                        starting.resume = token
                        await scheduler.note_thread_known(token, done)
                        if recovered:
                            return
                        note = await resume_resolver.new_session_note(
                            chat_session_key=chat_session_key,
                            topic_key=topic_key,
                            engine_for_session=engine_resolution.engine,
                            context=context,
                        )
                        if note is not None:
                            tg.start_soon(partial(make_reply(cfg, msg), text=note))

                    try:
                        await run_job(
                            chat_id,
                            user_msg_id,
                            prompt_text,
                            None,
                            context,
                            msg.thread_id,
                            chat_session_key,
                            reply_ref,
                            note_first_known,
                            engine_override,
                            released_card,
                            on_session_saved=settle,
                            superseded=superseded,
                        )
                    finally:
                        settle()
                    return
                if resume_token is None:
                    resume_token = ResumeToken(engine="antigravity", value="")
                progress_ref = released_card or await _send_queued_progress(
                    cfg,
                    chat_id=chat_id,
                    user_msg_id=user_msg_id,
                    thread_id=msg.thread_id,
                    resume_token=resume_token,
                    context=context,
                )
                dropped_by = arrival_order.place(ticket)
                if dropped_by is not None:
                    # #1727: /cancel while the queued card was being sent.
                    await _close_dropped_card(
                        cfg,
                        chat_id=chat_id,
                        user_msg_id=user_msg_id,
                        thread_id=msg.thread_id,
                        progress_ref=progress_ref,
                        command=dropped_by,
                    )
                    return
                await scheduler.enqueue_resume(
                    chat_id,
                    user_msg_id,
                    prompt_text,
                    resume_token,
                    context,
                    msg.thread_id,
                    chat_session_key,
                    progress_ref,
                    superseded,
                    msg.received_at,
                    fresh,
                    save_topic=resolved.context_source != "plan_card",
                )
                arrival_order.done(ticket)

            async def stop_outdated_work(
                msg: TelegramIncomingMessage,
                resolved: ResolvedMessage,
                engine: EngineId,
                topic_key: tuple[int, int] | None,
                chat_session_key: tuple[int, int | None] | None,
                reply_id: int | None,
            ) -> None:
                """#1918: beside the prompt's own way to the queue, which can
                wait for its Telegram messages."""
                context, token = resolved.context, resolved.resume_token
                if token is None and reply_id is not None:
                    ref = MessageRef(channel_id=msg.chat_id, message_id=reply_id)
                    if (running := state.running_tasks.get(ref)) is not None:
                        if running.resume is None:
                            return  # still starting: nothing old in it
                        token, context = running.resume, running.context
                if token is None:
                    token = await resume_resolver.stored_token(
                        chat_session_key=chat_session_key,
                        topic_key=topic_key,
                        engine_for_session=engine,
                        context=context,
                    )
                # One already in line runs first, under what it was sent with.
                if token is None or scheduler.has_unstarted(token):
                    return
                job = ThreadJob(
                    chat_id=msg.chat_id,
                    user_msg_id=msg.message_id,
                    text="",
                    resume_token=token,
                    context=attended_context(context),
                    thread_id=msg.thread_id,
                )
                try:
                    await close_outdated_session(
                        job, options_for=_job_run_options, cwd_for=_job_run_cwd
                    )
                except Exception:  # noqa: BLE001 — the queue closes it later
                    logger.warning("prompt.stop_outdated_failed", exc_info=True)

            async def _try_steer(
                *,
                msg: TelegramIncomingMessage,
                prompt_text: str,
                resolved: ResolvedMessage,
                engine: EngineId,
                topic_key: tuple[int, int] | None,
                chat_session_key: tuple[int, int | None] | None,
                reply_id: int | None,
                followup_override: str | None,
                handled: Callable[[], None],
            ) -> bool:
                """#775: steer a plain-text/voice prompt into the chat's live
                Claude session when the follow-up mode says so. The target is
                the session this prompt would otherwise queue behind."""

                async def steer_target() -> ResumeToken | None:
                    token = resolved.resume_token
                    if token is None and reply_id is not None:
                        running = state.running_tasks.get(
                            MessageRef(channel_id=msg.chat_id, message_id=reply_id)
                        )
                        token = running.resume if running is not None else None
                    if token is None:
                        token = await resume_resolver.stored_token(
                            chat_session_key=chat_session_key,
                            topic_key=topic_key,
                            engine_for_session=engine,
                            context=resolved.context,
                        )
                    return token

                topic_thread_id = topic_key[1] if topic_key is not None else None

                async def run_options_for(target: ResumeToken) -> object:
                    options = await _resolve_engine_run_options(
                        msg.chat_id,
                        topic_thread_id,
                        target.engine,
                        chat_prefs=state.chat_prefs,
                        topic_store=state.topic_store,
                    )
                    options = _hold_to_arrival_mode(
                        options,
                        chat_id=msg.chat_id,
                        user_msg_id=msg.message_id,
                        engine=target.engine,
                        context=resolved.context,
                        runtime=cfg.runtime,
                    )
                    return _unless_mode_changing(
                        msg.chat_id,
                        _apply_trigger_overrides(
                            options, resolved.context, engine=target.engine, log=False
                        ),
                    )

                async def run_cwd_for() -> Path | None:
                    # #996: an idle live session spawned in another
                    # project/branch takes the queue path (close + resume).
                    return await anyio.to_thread.run_sync(
                        cfg.runtime.resolve_run_cwd, resolved.context
                    )

                # #1868: text that was the answer to an open question has been
                # taken as one; a voice note is judged here.
                may_answer = msg.voice is not None and not (
                    msg.reply_to_is_self
                    and is_finished_message(msg.reply_to_text)
                    and resolved.resume_token is None
                    and MessageRef(channel_id=msg.chat_id, message_id=reply_id or 0)
                    not in state.running_tasks
                )
                return await maybe_steer(
                    cfg,
                    chat_id=msg.chat_id,
                    user_msg_id=msg.message_id,
                    thread_id=msg.thread_id,
                    topic_thread_id=topic_thread_id,
                    prompt_text=prompt_text,
                    engine=engine,
                    resume_token=None,
                    resolve_token=steer_target,
                    override=followup_override,
                    running_tasks=state.running_tasks,
                    chat_prefs=state.chat_prefs,
                    topic_store=state.topic_store,
                    run_options=run_options_for,
                    run_cwd=run_cwd_for,
                    thread_filter=thread_filter_for(msg),
                    queued_ahead=scheduler.has_unstarted,
                    received_at=msg.received_at,
                    sender_id=msg.sender_id,
                    may_answer=may_answer,
                    project=resolved.context.project if resolved.context else None,
                    handled=handled,
                )

            async def run_prompt_from_upload(
                msg: TelegramIncomingMessage,
                prompt_text: str,
                resolved: ResolvedMessage,
            ) -> None:
                reply_id = msg.reply_to_message_id
                reply_ref = (
                    MessageRef(
                        channel_id=msg.chat_id,
                        message_id=msg.reply_to_message_id,
                        thread_id=msg.thread_id,
                    )
                    if msg.reply_to_message_id is not None
                    else None
                )
                chat_session_key = _chat_session_key(
                    msg, store=state.chat_session_store
                )
                topic_key = resolve_topic_key(msg)
                await dispatch_prompt_run(
                    ticket=arrival_order.take(
                        _arrival_scope(msg, chat_session_key, topic_key)
                    ),
                    msg=msg,
                    prompt_text=prompt_text,
                    resolved=resolved,
                    topic_key=topic_key,
                    chat_session_key=chat_session_key,
                    reply_ref=reply_ref,
                    reply_id=reply_id,
                )

            # #1949: each sender's last few per topic, oldest first.
            topic_switches: dict[ForwardKey, deque[_TopicSwitch]] = {}

            def _switch_before(msg: TelegramIncomingMessage) -> _TopicSwitch | None:
                """#1959: its sender's last ``/<project>`` message before *msg* in
                this topic, unless that was over when *msg* came: then its sender
                knew. By message id, as *msg* may have waited since."""
                for switch in reversed(topic_switches.get(_forward_key(msg), ())):
                    if switch.message_id < msg.message_id:
                        return switch if switch.ended_at >= msg.received_at else None
                return None

            def _unbound_switch(msg: TelegramIncomingMessage) -> _TopicSwitch | None:
                """That one, when it hasn't switched the topic. Look before the
                topic's project is read: it may be on its way still."""
                switch = _switch_before(msg)
                return switch if switch is not None and not switch.bound else None

            async def topic_not_switched(
                msg: TelegramIncomingMessage,
                switch: _TopicSwitch | None,
                context: RunContext | None,
                ticket: arrival_order.Ticket | None = None,
                *,
                text: str = "This message wasn't handled: the one you sent just before"
                " it didn't change this topic's project. Send this one again to go on"
                " without that.",
            ) -> bool:
                """#1949, #1959: True when *msg* comes right behind *switch*, which
                didn't get the topic there: it is told so and nothing is done in
                the old project. *context*: the topic's, read after that look."""
                if (
                    switch is None
                    or (switch.wants is not None and switch.wants == context)
                    or (ticket is not None and ticket.dropped_by is not None)
                ):
                    return False
                logger.info(
                    "message.topic_not_switched",
                    chat_id=msg.chat_id,
                    user_msg_id=msg.message_id,
                )
                arrival_order.done(ticket)  # #1948
                settings_barrier.written()
                await make_reply(cfg, msg)(text=text)
                return True

            def _end_switch(pending: _PendingPrompt) -> None:
                if (switch := pending.topic_switch) is not None:
                    switch.ended_at = min(switch.ended_at, time.monotonic())
                    switch.landed()

            def _starts_nothing(
                pending: _PendingPrompt, resolved: ResolvedMessage
            ) -> bool:
                msg = pending.msg
                return (
                    not resolved.prompt.strip()
                    and resolved.resume_token is None
                    and not pending.forwards
                    and (
                        not (
                            msg.reply_quote_text
                            or msg.reply_reference_text
                            or msg.reply_to_text
                        )
                        or _reply_targets_running_progress(
                            state.running_tasks, msg.chat_id, msg.reply_to_message_id
                        )
                    )
                )

            def _switches_topic(
                pending: _PendingPrompt, *, alone: bool = False
            ) -> bool:
                """#1949: it changes the topic's project (``alone``: and starts
                nothing), or would if its directives were valid."""
                if (
                    state.topic_store is None
                    or pending.topic_key is None
                    or not pending.text.lstrip().startswith(("/", "@"))
                ):
                    return False
                try:
                    resolved = cfg.runtime.resolve_message(
                        text=pending.text,
                        reply_text=pending.msg.routing_reply_text,
                        ambient_context=pending.ambient_context,
                        chat_id=pending.msg.chat_id,
                    )
                except DirectiveError:
                    return True
                return resolved.context_source == "directives" and (
                    not alone or _starts_nothing(pending, resolved)
                )

            def _switch_first(
                msg: TelegramIncomingMessage, classification: MessageClassification
            ) -> None:
                """#1949: its sender's /<project> on its own that waits for more
                text in this topic is handled before /continue; what was merged
                with it or forwarded behind it is dropped, as any prompt there.
                #1959: before any other message that won't join it too, with all
                that waits with it. /cancel and /new drop it."""
                key = _forward_key(msg)
                # #2000: an album's caption isn't run as a command.
                album = classification.is_media_group_document
                command = None if album else classification.command_id
                pending = state.pending_prompts.get(key)
                if (
                    pending is None
                    or (classification.is_cancel and not album)
                    or command == "new"
                ):
                    return
                if command != "continue":
                    followup, text = split_followup_command(
                        command, classification.args_text
                    ) or (None, msg.text)
                    joins = msg.document is None and not _merge_block_reason(
                        pending,
                        replace(
                            pending,
                            text=text,
                            reply_id=msg.reply_to_message_id,
                            is_voice_transcribed=msg.voice is not None,
                            followup_override=followup,
                        ),
                    )
                    if not joins and _switches_topic(pending):
                        forward_coalescer.flush(key, reason=command or "switch")
                    return
                switch = replace(
                    pending,
                    text=pending.text
                    if pending.first_text is None
                    else pending.first_text,
                    forwards=[],
                    merged_message_ids=[],
                )
                if not _switches_topic(switch, alone=True):
                    return
                others = len(pending.merged_message_ids) + len(pending.forwards)
                if not others:
                    forward_coalescer.flush(key, reason=command)
                    return
                forward_coalescer.drop(key, reason="continue")
                tg.start_soon(_dispatch_pending_prompt, switch)
                tg.start_soon(
                    partial(
                        make_reply(cfg, pending.msg),
                        text=dropped_notice(others, command="continue"),
                    )
                )

            def _dispatch_pending_prompt(
                pending: _PendingPrompt,
            ) -> Coroutine[Any, Any, None]:
                # #1949: not in the coroutine, so that a message handled before
                # its task starts already waits for the switch, as for /ctx set.
                if _switches_topic(pending):
                    msg = pending.msg
                    pending.topic_switch = _TopicSwitch(
                        msg.message_id,
                        settings_barrier.announce(msg.chat_id, msg.message_id, "ctx"),
                    )
                    topic_switches.setdefault(
                        _forward_key(msg), deque(maxlen=100)
                    ).append(pending.topic_switch)
                return _dispatch_pending_prompt_in_line(pending)

            async def _dispatch_pending_prompt_in_line(pending: _PendingPrompt) -> None:
                # #1157: routed from the moment the coalescer hands it over;
                # #1164: and in line, in the order the coalescer hands over.
                route = first_start.route()
                ticket = arrival_order.take(
                    _arrival_scope(
                        pending.msg, pending.chat_session_key, pending.topic_key
                    )
                )
                try:
                    await _dispatch_pending_prompt_routed(pending, route, ticket)
                finally:
                    _end_switch(pending)
                    arrival_order.done(ticket)
                    first_start.close_route(route)

            def _route_to_plan(
                msg: TelegramIncomingMessage, resolved: ResolvedMessage
            ) -> ResolvedMessage:
                """#1829: a reply to a plan card, or the message after Let's
                discuss, goes to the plan's own conversation and project,
                which needn't be the chat's. A resume line, ``/<engine>``,
                ``/<project>`` or ``@branch`` in the message still decides."""
                plan = antigravity_plan.reply_plan(
                    msg.chat_id,
                    msg.reply_to_message_id,
                    msg.sender_id,
                    thread_filter_for(msg),
                )
                if (
                    plan is None
                    or resolved.resume_token is not None
                    or resolved.engine_override is not None
                    or resolved.context_source in ("directives", "reply_ctx")
                ):
                    return resolved
                context = attended_context(plan.context) or resolved.context
                logger.info(
                    "prompt.plan_conversation",
                    chat_id=msg.chat_id,
                    user_msg_id=msg.message_id,
                    engine=plan.engine,
                    session_id=plan.conversation_id,
                    request_id=plan.request_id,
                )
                return replace(
                    resolved,
                    resume_token=ResumeToken(
                        engine=plan.engine, value=plan.conversation_id
                    ),
                    context=context,
                    context_source="plan_card"
                    if context != resolved.context
                    else resolved.context_source,
                    leaves_chat_context=context != resolved.context,
                )

            async def _dispatch_pending_prompt_routed(
                pending: _PendingPrompt,
                route: first_start.Route,
                ticket: arrival_order.Ticket,
            ) -> None:
                msg = pending.msg

                async def reply(*, text: str) -> None:
                    """It won't run. #1948: /cancel isn't for it any more, however
                    long this waits for Telegram's send limit."""
                    arrival_order.done(ticket)
                    await make_reply(cfg, msg)(text=text)

                switch = pending.topic_switch
                decided = switch.decide if switch is not None else None
                unbound: _TopicSwitch | None = None  # the one before it
                if pending.settings_pending or switch is not None:
                    if await settings_late(msg, ticket):
                        return
                    if ticket.dropped_by is not None:
                        # #1949: before it changes the topic's project.
                        await reply(text=dropped_notice(1, command=ticket.dropped_by))
                        return
                    unbound = _unbound_switch(msg)
                    (
                        pending.chat_project,
                        pending.ambient_context,
                    ) = await resolve_ambient_context(msg.chat_id, pending.topic_key)
                try:
                    resolved = cfg.runtime.resolve_message(
                        text=pending.text,
                        reply_text=msg.routing_reply_text,
                        ambient_context=pending.ambient_context,
                        chat_id=msg.chat_id,
                    )
                except DirectiveError as exc:
                    if decided is not None:
                        decided(False)
                    await reply(text=error_reply(exc, DIRECTIVE_NEXT_STEP))
                    return
                if switch is not None:
                    switch.wants = resolved.context
                here = pending.ambient_context
                if not _names_its_project(resolved, here) and await topic_not_switched(
                    msg, unbound, here, ticket
                ):
                    return
                if _starts_nothing(pending, resolved):
                    # #1810: one tap in the command menu sends a bare
                    # `/<project>`; it used to run with the prompt "continue".
                    logger.info(
                        "prompt.directive_only",
                        chat_id=msg.chat_id,
                        user_msg_id=msg.message_id,
                    )
                    # #1949: it needs no place, and what comes next shouldn't
                    # wait for the topic's new name or the reply.
                    arrival_order.done(ticket)
                    text = pending.text.strip()
                    if not text:  # a voice note without speech
                        await reply(
                            text="Nothing was started: the message had no text."
                        )
                        return
                    # In a topic it still binds the topic, and now says so.
                    bound = await _maybe_update_topic_context(
                        cfg=cfg,
                        msg=msg,
                        topic_store=state.topic_store,
                        topic_key=pending.topic_key,
                        context=resolved.context,
                        context_source=resolved.context_source,
                        ran=False,
                        decided=decided,
                    )
                    project = _format_context(cfg.runtime, resolved.context)
                    await reply(
                        text=(f"This topic now uses {project}. " if bound else "")
                        + f"Nothing was started: there's no message after {text}."
                        f" Add what you want done, for example: {text} fix the"
                        " failing tests"
                    )
                    return
                resolved = _route_to_plan(msg, resolved)
                if pending.is_voice_transcribed:
                    # replace(), so leaves_chat_context comes along (#1755).
                    resolved = replace(
                        resolved, prompt=f"(voice transcribed) {resolved.prompt}"
                    )

                prompt_text = resolved.prompt
                if pending.forwards:
                    forwarded = [
                        text
                        for _, text in sorted(
                            pending.forwards,
                            key=lambda item: item[0],
                        )
                    ]
                    prompt_text = _format_forwarded_prompt(
                        forwarded,
                        prompt_text,
                    )

                _effective_context, ok = await ensure_topic_context(
                    msg=msg,
                    resolved=resolved,
                    ambient_context=pending.ambient_context,
                    topic_key=pending.topic_key,
                    chat_project=pending.chat_project,
                    reply=reply,
                    decided=decided,
                )
                _end_switch(pending)  # not when its run is over
                if not ok:
                    return
                await dispatch_prompt_run(
                    route=route,
                    ticket=ticket,
                    msg=msg,
                    prompt_text=prompt_text,
                    resolved=resolved,
                    topic_key=pending.topic_key,
                    chat_session_key=pending.chat_session_key,
                    reply_ref=pending.reply_ref,
                    reply_id=pending.reply_id,
                    # #775: plain text / voice transcripts may steer;
                    # anything carrying forwards always queues.
                    steerable=not pending.forwards,
                    followup_override=pending.followup_override,
                )

            async def saved_session(msg: TelegramIncomingMessage) -> ResumeToken | None:
                """What the sender's next message here would go on with: after the
                settings sent before *msg*, and in the project a prompt gets."""
                if not await settings_barrier.wait_before(
                    msg.chat_id, msg.message_id, waiter="cancel"
                ):
                    raise TimeoutError("settings are still being saved")
                if thread_filter_for(msg) is None:  # a reply's chain is no topic
                    msg = replace(msg, thread_id=None)
                topic_key = resolve_topic_key(msg)
                _, ambient = await resolve_ambient_context(msg.chat_id, topic_key)
                context = cfg.runtime.resolve_message(
                    text="",
                    reply_text=None,
                    ambient_context=ambient,
                    chat_id=msg.chat_id,
                ).context
                resolution = await resolve_engine_defaults(
                    explicit_engine=None,
                    context=context,
                    chat_id=msg.chat_id,
                    topic_key=topic_key,
                )
                return await resume_resolver.stored_token(
                    chat_session_key=_chat_session_key(
                        msg, store=state.chat_session_store
                    ),
                    topic_key=topic_key,
                    engine_for_session=resolution.engine,
                    context=context,
                )

            async def _dispatch_continue(
                msg: TelegramIncomingMessage,
                prompt_text: str,
                ctx: TelegramMsgContext,
                ticket: arrival_order.Ticket,
            ) -> None:
                """#1887: ``/continue`` waits for the settings commands sent
                before it, as a prompt does: mode, engine and project."""
                try:
                    if await settings_late(msg, ticket):
                        return
                    unbound = _unbound_switch(msg)
                    _, ambient_context = await resolve_ambient_context(
                        ctx.chat_id, ctx.topic_key
                    )
                    if await topic_not_switched(
                        msg,
                        unbound,
                        ambient_context,
                        ticket,
                        text="/continue wasn't started: the message you sent just"
                        " before it didn't change this topic's project. Send"
                        " /continue again to go on without it.",
                    ):
                        return
                    try:
                        resolved = cfg.runtime.resolve_message(
                            text=prompt_text,
                            reply_text=msg.routing_reply_text,
                            ambient_context=ambient_context,
                            chat_id=ctx.chat_id,
                        )
                    except DirectiveError as exc:
                        arrival_order.done(ticket)  # #1948
                        await make_reply(cfg, msg)(
                            text=error_reply(exc, DIRECTIVE_NEXT_STEP)
                        )
                        return
                    engine_resolution = await resolve_engine_defaults(
                        explicit_engine=resolved.engine_override,
                        context=resolved.context,
                        chat_id=ctx.chat_id,
                        topic_key=ctx.topic_key,
                    )
                    if engine_resolution.engine == "codex":
                        await goal_checked(msg)  # #1993
                    continue_token = ResumeToken(
                        engine=engine_resolution.engine,
                        value="",
                        is_continue=True,
                    )
                    await dispatch_prompt_run(
                        ticket=ticket,
                        msg=msg,
                        prompt_text=resolved.prompt,
                        resolved=replace(resolved, resume_token=continue_token),
                        topic_key=ctx.topic_key,
                        chat_session_key=ctx.chat_session_key,
                        reply_ref=ctx.reply_ref,
                        reply_id=ctx.reply_id,
                    )
                finally:
                    arrival_order.done(ticket)

            forward_coalescer = ForwardCoalescer(
                task_group=tg,
                debounce_s=state.forward_coalesce_s,
                sleep=sleep,
                dispatch=_dispatch_pending_prompt,
                pending=state.pending_prompts,
            )

            # #1298: auto-put uploads still saving (their worktree lookup runs
            # in a worker thread), so a finite poller waits for them as it
            # does for voice notes, not on a checkpoint count.
            uploads_in_flight: set[anyio.Event] = set()
            in_line: list[_InLine] = []

            def track_upload(
                msg: TelegramIncomingMessage, placed: Callable[[], None]
            ) -> tuple[anyio.CancelScope, Callable[[], None]]:
                """#1914: ``/cancel`` and ``/new`` stop the upload through the
                scope, until the returned function is called: it has its place
                in the arrival line, its files are saved, or it is over."""
                upload = _InLine(msg, upload=True)
                in_line.append(upload)

                def joined() -> None:
                    placed()
                    if upload in in_line:
                        in_line.remove(upload)

                return upload.scope, joined

            def start_upload(
                msg: TelegramIncomingMessage,
                ambient_context: RunContext | None,
                settings_pending: bool,
                handler: Any,
                *args: Any,
            ) -> None:
                """Runs ``handler(*args, ambient_context, topic_store)``."""
                # Registered before the task starts, so the wait can't miss it.
                done = anyio.Event()
                uploads_in_flight.add(done)
                scope, placed = track_upload(
                    msg,
                    arrival_order.arrive(msg.chat_id, msg.thread_id),  # #1822
                )
                if handler is handle_prompt_upload:
                    args = (*args, placed)

                async def _run() -> None:
                    arrival_order.UPLOADED.set(placed)
                    try:
                        with scope:
                            context = ambient_context
                            if settings_pending:
                                dropped, context = await settled_in_line(msg)
                                if dropped:
                                    return
                            await handler(*args, context, state.topic_store)
                    except Exception as exc:  # noqa: BLE001
                        # #1578: one upload must never cancel the main task
                        # group (and with it every run in every chat).
                        logger.error(
                            "file_transfer.upload_failed",
                            error=str(exc),
                            error_type=type(exc).__name__,
                        )
                    finally:
                        placed()
                        uploads_in_flight.discard(done)
                        done.set()

                tg.start_soon(_run)

            async def handle_prompt_upload(
                msg: TelegramIncomingMessage,
                caption_text: str,
                settings_pending: bool,
                placed: Callable[[], None],
                ambient_context: RunContext | None,
                topic_store: TopicStateStore | None,
            ) -> None:
                resolved = await resolve_prompt_message(
                    msg,
                    caption_text,
                    ambient_context,
                    settings_pending=settings_pending,
                )
                if resolved is None:
                    return
                saved = await save_file_put(
                    cfg,
                    msg,
                    "",
                    resolved.context,
                    topic_store,
                )
                if saved is None:
                    # #1365: the error is out; never drop the caption silently.
                    if resolved.prompt.strip():
                        await make_reply(cfg, msg)(text=PROMPT_NOT_SENT)
                    return
                annotation = f"[uploaded file: {saved.rel_path.as_posix()}]"
                prompt = _build_upload_prompt(resolved.prompt, annotation)
                placed()  # it joins the line now: the run may last for hours
                await run_prompt_from_upload(msg, prompt, resolved)

            media_group_buffer = MediaGroupBuffer(
                task_group=tg,
                debounce_s=state.media_group_debounce_s,
                sleep=sleep,
                cfg=cfg,
                chat_prefs=state.chat_prefs,
                topic_store=state.topic_store,
                bot_username=state.bot_username,
                command_ids=lambda: state.command_ids,
                reserved_chat_commands=state.reserved_chat_commands,
                groups=state.media_groups,
                run_prompt_from_upload=run_prompt_from_upload,
                resolve_prompt_message=resolve_prompt_message,
                settled_in_line=lambda msg, sent_in: settled_in_line(msg, sent_in),
                track_upload=track_upload,
            )

            async def resolve_ambient_context(
                chat_id: int, topic_key: tuple[int, int] | None
            ) -> tuple[str | None, RunContext | None]:
                """``(chat_project, ambient_context)`` for a chat/topic: the
                topic's ``/ctx`` binding, else the chat's, else the chat's
                project. Shared by messages and button taps (#997)."""
                chat_project = (
                    _topics_chat_project(cfg, chat_id) if cfg.topics.enabled else None
                )
                bound_context = (
                    await state.topic_store.get_context(*topic_key)
                    if state.topic_store is not None and topic_key is not None
                    else None
                )
                chat_bound_context = None
                if state.chat_prefs is not None:
                    chat_bound_context = await state.chat_prefs.get_context(chat_id)
                if bound_context is not None:
                    ambient_context = _merge_topic_context(
                        chat_project=chat_project, bound=bound_context
                    )
                elif chat_bound_context is not None:
                    ambient_context = chat_bound_context
                else:
                    ambient_context = _merge_topic_context(
                        chat_project=chat_project, bound=None
                    )
                return chat_project, ambient_context

            async def settings_late(
                msg: TelegramIncomingMessage,
                ticket: arrival_order.Ticket | None = None,
                sent_in: _SentIn | None = None,
            ) -> bool:
                """#1265: wait for the settings commands sent before *msg*. True
                when one is still being written: *msg* never runs, and is told so,
                rather than in the old project or mode."""
                if sent_in is not None:
                    await sent_in.looked.wait()
                    landed = sent_in.known
                else:
                    landed = await settings_barrier.wait_before(
                        msg.chat_id, msg.message_id
                    )
                if landed or (ticket is not None and ticket.dropped_by is not None):
                    return False
                arrival_order.done(ticket)  # #1948: before a reply that can wait
                await make_reply(cfg, msg)(text=settings_barrier.NOT_HANDLED)
                return True

            async def settled_in_line(
                msg: TelegramIncomingMessage, sent_in: _SentIn | None = None
            ) -> tuple[bool, RunContext | None]:
                """The same with a place in the arrival order, for a message
                that has none: True when /new or /cancel dropped it meanwhile, the
                settings took too long or the topic wasn't switched (and it was
                told so). *sent_in*: an upload's, which stays there (#1960)."""
                ticket = arrival_order.take(
                    _arrival_scope(
                        msg,
                        _chat_session_key(msg, store=state.chat_session_store),
                        resolve_topic_key(msg),
                    )
                )
                try:
                    if await settings_late(msg, ticket, sent_in):
                        return True, None
                    unbound = _unbound_switch(msg)
                    if sent_in is not None:
                        context = sent_in.context
                    else:
                        _, context = await resolve_ambient_context(
                            msg.chat_id, resolve_topic_key(msg)
                        )
                    if (
                        unbound is not None
                        and sent_in is not None
                        # Else the caption's project isn't looked at.
                        and cfg.files.auto_put_mode == "prompt"
                        and msg.text.strip()
                        and parse_slash_command(msg.text)[0] != "file"
                    ):
                        # A wrong caption is reported where it's used.
                        with contextlib.suppress(DirectiveError):
                            resolved = cfg.runtime.resolve_message(
                                text=msg.text,
                                reply_text=msg.routing_reply_text,
                                ambient_context=context,
                                chat_id=msg.chat_id,
                            )
                            if _names_its_project(resolved, context):
                                unbound = None
                    if await topic_not_switched(msg, unbound, context, ticket):
                        return True, None
                finally:
                    arrival_order.done(ticket)
                if ticket.dropped_by is None:
                    return False, context
                await make_reply(cfg, msg)(
                    text=dropped_notice(1, command=ticket.dropped_by)
                )
                return True, None

            async def command_context(
                msg: TelegramIncomingMessage, command_id: str
            ) -> tuple[bool, RunContext | None]:
                """#1959: the same for a command. Only ``/at`` is a prompt, which
                /new and /cancel can drop; a settings command has waited for the
                ones before it itself (#1296)."""
                if command_id == "at":
                    return await settled_in_line(msg)
                if (
                    command_id not in settings_barrier.SETTINGS_COMMANDS
                    and await settings_late(msg)
                ):
                    return True, None
                unbound = _unbound_switch(msg)
                _, context = await resolve_ambient_context(
                    msg.chat_id, resolve_topic_key(msg)
                )
                return await topic_not_switched(msg, unbound, context), context

            def callback_topic_key(
                chat_id: int, thread_id: int | None
            ) -> tuple[int, int] | None:
                # Same topic-key rule as a message (`_topic_key`).
                if (
                    state.topic_store is not None
                    and thread_id is not None
                    and _topics_chat_allowed(
                        cfg, chat_id, scope_chat_ids=state.topics_chat_ids
                    )
                ):
                    return (chat_id, thread_id)
                return None

            async def callback_ambient_context(
                chat_id: int, topic_key: tuple[int, int] | None
            ) -> RunContext | None:
                _, ambient_context = await resolve_ambient_context(chat_id, topic_key)
                return ambient_context

            async def build_message_context(
                msg: TelegramIncomingMessage,
            ) -> TelegramMsgContext:
                chat_id = msg.chat_id
                reply_id = msg.reply_to_message_id
                reply_ref = (
                    MessageRef(channel_id=chat_id, message_id=reply_id)
                    if reply_id is not None
                    else None
                )
                topic_key = resolve_topic_key(msg)
                chat_session_key = _chat_session_key(
                    msg, store=state.chat_session_store
                )
                stateful_mode = topic_key is not None or chat_session_key is not None
                chat_project, ambient_context = await resolve_ambient_context(
                    chat_id, topic_key
                )
                return TelegramMsgContext(
                    chat_id=chat_id,
                    thread_id=msg.thread_id,
                    reply_id=reply_id,
                    reply_ref=reply_ref,
                    topic_key=topic_key,
                    chat_session_key=chat_session_key,
                    stateful_mode=stateful_mode,
                    chat_project=chat_project,
                    ambient_context=ambient_context,
                )

            async def hidden_context_line(msg: TelegramIncomingMessage) -> str | None:
                """#243: with the 🏷 line hidden for the engine that wrote the
                replied-to message (its resume line's, else the chat's), the
                ``dir:`` line Untether recorded for that session, or "". None
                when the message has its own 🏷 line, or there is nothing to
                replace. #1870: it may have been hidden only back then."""
                from ..runner_bridge import _load_footer_settings

                text = msg.reply_to_text or ""
                reply_text = strip_context_lines(text)
                topic_key = resolve_topic_key(msg)
                _, ambient_context = await resolve_ambient_context(
                    msg.chat_id, topic_key
                )
                resolved = cfg.runtime.resolve_message(
                    text="",
                    reply_text=reply_text,
                    ambient_context=ambient_context,
                    chat_id=msg.chat_id,
                )
                token = resolved.resume_token
                ran_in = (
                    session_run_context(token.engine, token.value, msg.chat_id)
                    if token is not None
                    else None
                )
                if ran_in is not None and (
                    ran_in.project is None
                    or cfg.runtime.normalize_project_key(ran_in.project) is None
                ):
                    ran_in = None  # e.g. removed from the config since
                if ran_in is None and not has_context_line(text):
                    return None
                resolution = await resolve_engine_defaults(
                    explicit_engine=token.engine if token is not None else None,
                    context=resolved.context,
                    chat_id=msg.chat_id,
                    topic_key=topic_key,
                )
                options = await _resolve_engine_run_options(
                    msg.chat_id,
                    topic_key[1] if topic_key is not None else None,
                    resolution.engine,
                    chat_prefs=state.chat_prefs,
                    topic_store=state.topic_store,
                )
                shown = options.show_info_line if options is not None else None
                if shown is None:
                    shown = _load_footer_settings().show_info_line
                if shown and shows_context_footer(text):
                    return None
                line = cfg.runtime.format_context_line(ran_in)
                return f"\N{LABEL} {line}" if line else ""

            def stop_command(msg: TelegramIncomingMessage) -> str | None:
                """``cancel`` or ``new`` when *msg* is that command."""
                found = _classify_message(msg, files_enabled=cfg.files.enabled)
                if found.is_forward_candidate or found.is_media_group_document:
                    return None
                if found.is_cancel:
                    return "cancel"
                return "new" if found.command_id == "new" else None

            def drops_waiting(msg: TelegramIncomingMessage, command: str) -> bool:
                """A ``/cancel`` in reply to a card is about that card's run
                only, not what its sender has on the way (#1894)."""
                return command == "new" or msg.reply_to_message_id is None

            def drop_albums(msg: TelegramIncomingMessage) -> None:
                command = stop_command(msg)
                if command is not None and drops_waiting(msg, command):
                    media_group_buffer.drop(msg, command=command)

            def is_for_bot(msg: TelegramIncomingMessage) -> bool:
                """Whatever the listen mode is."""
                return should_trigger_run(
                    msg,
                    bot_username=state.bot_username,
                    runtime=cfg.runtime,
                    command_ids=state.command_ids,
                    reserved_chat_commands=state.reserved_chat_commands,
                )

            async def route_message(
                msg: TelegramIncomingMessage,
                *,
                dropped_in_line: bool = False,
                waiting: _InLine | None = None,
            ) -> None:
                if thread_filter_for(msg) is not None:
                    note_thread_scoped_chat(msg.chat_id)  # #1591
                reply = make_reply(cfg, msg)
                classification = _classify_message(msg, files_enabled=cfg.files.enabled)
                text = classification.text
                is_voice_transcribed = False
                if classification.is_forward_candidate:
                    forward_coalescer.attach_forward(msg)
                    return
                forward_key = _forward_key(msg)
                # #1949: before the first await: its window or the lookup of
                # who sent it may end meanwhile.
                _switch_first(msg, classification)
                if classification.is_media_group_document:
                    sent_in = media_group_buffer.add(msg)
                    if sent_in is None:
                        return
                    if settings_barrier.pending_before(msg.chat_id, msg.message_id):
                        note_sent_in_soon(msg, sent_in)
                    else:  # before the next message, as for any other
                        await note_sent_in(msg, sent_in)
                    return
                settings_pending = (
                    settings_barrier.pending_before(msg.chat_id, msg.message_id)
                    # #1959: also one that was refused, and says so just now.
                    or _switch_before(msg) is not None
                )
                ctx = await build_message_context(msg)
                chat_id = ctx.chat_id
                reply_id = ctx.reply_id
                reply_ref = ctx.reply_ref
                topic_key = ctx.topic_key
                chat_session_key = ctx.chat_session_key
                stateful_mode = ctx.stateful_mode
                chat_project = ctx.chat_project
                ambient_context = ctx.ambient_context

                command_id = classification.command_id
                args_text = classification.args_text
                # #775: `/steer <text>` / `/queue <text>` — the text runs as a
                # prompt with a one-message follow-up mode override.
                followup_override: str | None = None
                followup_split = split_followup_command(command_id, args_text)
                if followup_split is not None:
                    followup_override, text = followup_split
                    command_id = None
                    args_text = ""

                # #807: a command is a barrier for the coalesce window. Session
                # control drops the pending prompt (visibly); any other command
                # dispatches it first (best-effort: the prompt is dispatched
                # before the command is handled, not guaranteed to run first).
                barrier_drop = _apply_command_barrier(
                    forward_coalescer,
                    forward_key,
                    command_id=command_id,
                    is_cancel=classification.is_cancel,
                    reserved_commands=state.reserved_commands,
                )
                if barrier_drop is not None:
                    dropped, barrier_command = barrier_drop
                    tg.start_soon(
                        partial(
                            make_reply(cfg, dropped.msg),
                            text=_dropped_prompt_notice(
                                dropped, command=barrier_command
                            ),
                        )
                    )

                drop_albums(msg)
                album_dropped = await media_group_buffer.dropped_by(msg)

                if classification.is_cancel:
                    # #1084: the 🗑️ notice above is this /cancel's reply when
                    # it dropped a prompt — no "nothing running" as well.
                    tg.start_soon(
                        partial(
                            handle_cancel,
                            cfg,
                            msg,
                            state.running_tasks,
                            scheduler,
                            dropped_pending=barrier_drop is not None
                            or album_dropped
                            or dropped_in_line,
                        )
                    )
                    tg.start_soon(
                        pause_saved_goal,
                        cfg,
                        msg,
                        state.running_tasks,
                        saved_session,
                        scheduler.reset_guard(chat_id, msg.thread_id),
                    )
                    return

                if command_id == "continue":
                    # #1829: it names its own conversation.
                    antigravity_plan.reply_plan(
                        chat_id, None, msg.sender_id, thread_filter_for(msg)
                    )
                    # #1887: in line before the next update, then off the loop.
                    tg.start_soon(
                        _dispatch_continue,
                        msg,
                        args_text.strip(),
                        ctx,
                        arrival_order.take(
                            _arrival_scope(msg, chat_session_key, topic_key)
                        ),
                    )
                    return
                if (
                    command_id == "file"
                    and msg.document is not None
                    and cfg.files.enabled
                ):
                    start_upload(
                        msg,
                        ambient_context,
                        settings_pending,
                        handle_file_command,
                        cfg,
                        msg,
                        args_text,
                    )
                    return
                if command_id is not None and _dispatch_builtin_command(
                    ctx=TelegramCommandContext(
                        cfg=cfg,
                        msg=msg,
                        args_text=args_text,
                        ambient_context=ambient_context,
                        topic_store=state.topic_store,
                        chat_prefs=state.chat_prefs,
                        resolved_scope=state.resolved_topics_scope,
                        scope_chat_ids=state.topics_chat_ids,
                        reply=reply,
                        task_group=tg,
                        running_tasks=state.running_tasks,
                        chat_session_store=state.chat_session_store,
                        chat_session_key=chat_session_key,
                        scheduler=scheduler,
                        settled_context=partial(command_context, msg, command_id)
                        if settings_pending
                        else None,
                    ),
                    command_id=command_id,
                ):
                    return

                if not is_for_bot(msg):
                    # #1875: only in a chat's line (``route_update``), so it
                    # never holds the update loop.
                    await settings_barrier.wait_before(
                        chat_id, msg.message_id, listen=True
                    )
                    listen_mode = await resolve_listen_mode(
                        chat_id=chat_id,
                        thread_id=msg.thread_id,
                        chat_prefs=state.chat_prefs,
                        topic_store=state.topic_store,
                    )
                    if listen_mode == "mentions":
                        return
                if waiting is not None:
                    waiting.routing = True

                if msg.voice is not None:
                    from ..triggers.ssrf import parse_networks

                    text = await transcribe_voice(
                        bot=cfg.bot,
                        msg=msg,
                        enabled=cfg.voice_transcription,
                        model=cfg.voice_transcription_model,
                        max_bytes=cfg.voice_max_bytes,
                        reply=reply,
                        base_url=cfg.voice_transcription_base_url,
                        api_key=(
                            cfg.voice_transcription_api_key.get_secret_value()
                            if cfg.voice_transcription_api_key is not None
                            else None
                        ),
                        url_allowlist=parse_networks(
                            cfg.voice_transcription_url_allowlist
                        ),
                        language=cfg.voice_transcription_language,
                        # #703: unset → the shipped vocabulary default;
                        # explicit "" → omit the parameter.
                        prompt=resolve_transcription_prompt(
                            cfg.voice_transcription_prompt
                        ),
                    )
                    if text is None:
                        return
                    is_voice_transcribed = True
                    if cfg.voice_show_transcription:
                        await reply(text=f"🎙 {text}")
                if msg.document is not None:
                    if cfg.files.enabled and cfg.files.auto_put:
                        caption_text = text.strip()
                        if cfg.files.auto_put_mode == "prompt" and caption_text:
                            start_upload(
                                msg,
                                ambient_context,
                                False,  # it waits itself, where it can be dropped
                                handle_prompt_upload,
                                msg,
                                caption_text,
                                settings_pending,
                            )
                        elif not caption_text:
                            start_upload(
                                msg,
                                ambient_context,
                                settings_pending,
                                handle_file_put_default,
                                cfg,
                                msg,
                            )
                        else:
                            start_upload(
                                msg,
                                ambient_context,
                                settings_pending,
                                handle_file_put_default,
                                cfg,
                                msg,
                            )
                    elif cfg.files.enabled:
                        tg.start_soon(
                            partial(reply, text=FILE_PUT_USAGE),
                        )
                    return
                if command_id is not None and command_id not in state.reserved_commands:
                    if command_id not in state.command_ids:
                        refresh_commands()
                    if command_id in state.command_ids:
                        engine_resolution = await resolve_engine_defaults(
                            explicit_engine=None,
                            context=ambient_context,
                            chat_id=chat_id,
                            topic_key=topic_key,
                        )
                        default_engine_override = (
                            engine_resolution.engine
                            if engine_resolution.source
                            in {"directive", "topic_default", "chat_default"}
                            else None
                        )
                        overrides_thread_id = (
                            topic_key[1] if topic_key is not None else None
                        )
                        engine_overrides_resolver = partial(
                            _resolve_engine_run_options,
                            chat_id,
                            overrides_thread_id,
                            chat_prefs=state.chat_prefs,
                            topic_store=state.topic_store,
                        )

                        async def dispatch_settled(*args: Any) -> None:
                            """After the settings commands sent before it (#1804,
                            #1959). The engine is the last but one."""
                            refused, context = await command_context(msg, command_id)
                            if refused:
                                return
                            resolution = await resolve_engine_defaults(
                                explicit_engine=None,
                                context=context,
                                chat_id=chat_id,
                                topic_key=topic_key,
                            )
                            chosen = resolution.source in {
                                "directive",
                                "topic_default",
                                "chat_default",
                            }
                            await dispatch_command(
                                *args[:-2],
                                resolution.engine if chosen else None,
                                args[-1],
                                ambient_context=context,
                            )

                        # #1265: settings commands hold the prompts after them
                        # (#1539: and wait for the ones before them).
                        (
                            settings_barrier.Guarded(
                                tg,
                                msg.chat_id,
                                msg.message_id,
                                wait=True,
                                command=command_id,
                                args=args_text,
                            )
                            if command_id in settings_barrier.SETTINGS_COMMANDS
                            else tg
                        ).start_soon(
                            # #950: /at freezes the engine + context a plain
                            # prompt here would use (topic/chat defaults).
                            dispatch_settled
                            if settings_pending
                            and command_id not in _CONTEXT_FREE_COMMANDS
                            else partial(
                                dispatch_command, ambient_context=ambient_context
                            ),
                            cfg,
                            msg,
                            text,
                            command_id,
                            args_text,
                            state.running_tasks,
                            scheduler,
                            wrap_on_thread_known(
                                scheduler.note_thread_known,
                                topic_key,
                                chat_session_key,
                                superseded=scheduler.reset_guard(
                                    chat_id, msg.thread_id
                                ),
                            ),
                            stateful_mode,
                            default_engine_override,
                            engine_overrides_resolver,
                        )
                        return

                # A1: Intercept text as AskUserQuestion reply if one is pending
                # (#1827: `/steer` and `/queue` text is a prompt, never one)
                if text and not is_voice_transcribed and followup_override is None:
                    from ..interactive.questions import (
                        answer_ask_question,
                        arrived_unread,
                        ask_flow_is_secret,
                        awaits_text_from,
                        get_ask_question_flow_by_id,
                        just_answered,
                        note_answer,
                        open_ask_requests,
                        open_question_text,
                        questions_in_text,
                        quote_is_of_another_question,
                        reply_is_to_another_question,
                        request_stopping,
                        typed_answer_target,
                    )
                    from ..runner_bridge import (
                        SECRET_NOT_SENT,
                        asking_session_is,
                        retire_answered_keyboard,
                    )
                    from .approval_originator import (
                        answer_refusal,
                        mode_refusal,
                        settings_refusal,
                    )
                    from .commands.ask_question import (
                        ANSWERS_NOT_SENT,
                        send_next_ask_question_message,
                        take_typed_answer,
                    )

                    def say(
                        text: str, *, asks: tuple[str, int | None] | None = None
                    ) -> None:
                        # Off the update loop: a busy outbox holds a send for
                        # seconds, and no chat's taps or messages would be
                        # handled meanwhile. What the answer changes is done
                        # before, so nothing later can overtake it.
                        tg.start_soon(_reply_about, reply, chat_id, text, asks)

                    # #1274: only a question raised in this message's topic.
                    ask_thread_filter = thread_filter_for(msg)
                    # #1827: a reply (or a resume line in the text) that names
                    # another conversation is for that one, and so is text that
                    # starts with a directive.
                    ask_request_filter: Callable[[str], bool] | None = None
                    starts_new_run = False
                    named_session: ResumeToken | None = None
                    try:
                        aimed = cfg.runtime.resolve_message(
                            text=text,
                            reply_text=msg.routing_reply_text,
                            ambient_context=ambient_context,
                            chat_id=chat_id,
                        )
                    except DirectiveError:
                        starts_new_run = True  # answered with the error below
                    else:
                        starts_new_run = bool(aimed.prompt.strip()) and (
                            aimed.engine_override is not None
                            or aimed.context_source == "directives"
                        )
                        replied_run = (
                            state.running_tasks.get(
                                MessageRef(channel_id=chat_id, message_id=reply_id)
                            )
                            if reply_id is not None
                            else None
                        )
                        aimed_at = named_session = aimed.resume_token
                        if aimed_at is None and replied_run is not None:
                            # A live card with its resume line hidden.
                            aimed_at = replied_run.resume or ResumeToken(
                                engine="", value=""
                            )
                        if aimed_at is not None:
                            ask_request_filter = partial(
                                asking_session_is, session_id=aimed_at.value
                            )
                    ask_open = open_ask_requests(msg.chat_id, ask_thread_filter)
                    replied_text = msg.reply_to_text if msg.reply_to_is_self else None
                    # What the message replied to is about, as recorded when it
                    # was sent.
                    about = (
                        message_about(chat_id, reply_id)
                        if reply_id is not None
                        else None
                    )
                    replied_ask = (
                        (about.request_id, about.question)
                        if about is not None
                        else None
                    )
                    same_question = False
                    if ask_request_filter is None and is_finished_message(replied_text):
                        # #1868: with resume lines hidden nothing says whose
                        # answer this is, but it asks nothing: a new prompt.
                        ask_open = []
                        about = replied_ask = None
                    if (
                        about is not None
                        and about.question is None
                        and about.request_id not in ask_open
                    ):
                        # An approval: typed text can't answer it, and it's no
                        # answer to a question elsewhere either.
                        if not (
                            replied_text
                            and any(
                                questions_in_text(r, replied_text) for r in ask_open
                            )
                        ):
                            ask_open = []
                        about = replied_ask = None
                    if replied_ask is None and replied_text:
                        # Nothing recorded (a restart): the message's own words.
                        asking = [
                            (rid, max(asked))
                            for rid in ask_open
                            if (asked := questions_in_text(rid, replied_text))
                        ]
                        replied_ask = asking[0] if len(asking) == 1 else None
                        same_question = len(asking) > 1 and named_session is None
                    if (
                        replied_ask is not None
                        and named_session is not None
                        and not asking_session_is(replied_ask[0], named_session.value)
                    ):
                        # A resume line names another conversation: that wins.
                        about = replied_ask = None
                    if replied_ask is not None and replied_ask[0] in ask_open:
                        # The card replied to is that question's own.
                        ask_request_filter = partial(eq, replied_ask[0])
                    ask_req_id = (
                        typed_answer_target(
                            msg.chat_id,
                            ask_thread_filter,
                            ask_request_filter,
                            sender_id=msg.sender_id,
                        )
                        if ask_open
                        else None
                    )
                    flow = (
                        get_ask_question_flow_by_id(ask_req_id)
                        if ask_req_id is not None
                        else None
                    )
                    # After a tap on Other, whatever is typed is the answer.
                    typing = flow is not None and awaits_text_from(flow, msg.sender_id)
                    if ask_req_id is not None and (typing or not starts_new_run):
                        refusal = answer_refusal(
                            cfg,
                            ask_req_id,
                            chat_id=msg.chat_id,
                            sender_id=msg.sender_id,
                        ) or mode_refusal(
                            ask_req_id, chat_id=chat_id, message_id=msg.message_id
                        )
                        if refusal is not None:
                            say(refusal)
                            return
                        if same_question and not typing:
                            say(_SAME_QUESTION_TEXT)
                            return
                        if reply_id is not None and (
                            reply_is_to_another_question(
                                ask_req_id,
                                replied_text,
                                replied_ask,
                                notice=about is not None and about.notice,
                            )
                            or (
                                replied_text
                                and msg.reply_quote_text
                                and quote_is_of_another_question(
                                    ask_req_id, msg.reply_quote_text, replied_text
                                )
                            )
                        ):
                            logger.info(
                                "ask_user_question.reply_to_another_question",
                                request_id=ask_req_id,
                            )
                            say(
                                _OTHER_QUESTION_TEXT.format(
                                    _question_name(open_question_text(ask_req_id))
                                ),
                                asks=asked_by(ask_req_id),
                            )
                            return
                        if flow is not None and tap_holding(flow):  # #1922
                            say(_TAPPED_TEXT, asks=asked_by(ask_req_id))
                            return
                        # A reply to the question's own message has read it,
                        # unless that message only just moved on to it.
                        read = (
                            about is not None
                            and about.request_id == ask_req_id
                            and msg.received_at - about.changed_at >= TAP_GUARD_S
                        )
                        if not (typing or read) and (
                            arrived_unread(
                                ask_req_id,
                                msg.received_at,
                                TAP_GUARD_S,
                                first_shown(
                                    ask_req_id,
                                    flow.current_index if flow is not None else 0,
                                ),
                            )
                            # A reply says itself what it's for: only what was
                            # sent to that request just now holds it.
                            or just_answered(
                                msg.received_at,
                                TAP_GUARD_S,
                                msg.chat_id,
                                ask_thread_filter,
                                ask_request_filter,
                            )
                        ):
                            # #1818: the rest of the last answer, most likely.
                            # #1865: what comes right behind it is held too.
                            note_answer(ask_req_id, msg.received_at)
                            logger.info(
                                "ask_user_question.new_question_held",
                                request_id=ask_req_id,
                            )
                            say(_NEW_QUESTION_TEXT, asks=asked_by(ask_req_id))
                            return
                        # The echo stays about this question once it's over.
                        asked_here = asked_by(ask_req_id)
                        secret = ask_flow_is_secret(ask_req_id)
                        answered = None
                        if len(ask_open) > 1:
                            answered = _question_name(open_question_text(ask_req_id))
                        # #1850: an answer the turn can't take any more is never
                        # passed on as a prompt: the chat may be on another run.
                        if flow is not None and (
                            typing or flow.steer_uuid or len(flow.questions) > 1
                        ):
                            asked = flow.current_index

                            async def answer_flow(flow: Any) -> None:
                                if flow.steer_uuid and settings_pending:
                                    # #1850: as any message; the mode may be new.
                                    landed = await settings_barrier.wait_before(
                                        chat_id, msg.message_id, waiter="answer"
                                    )
                                    refusal = (
                                        settings_refusal(landed)
                                        or answer_refusal(  # #1133: as it is now
                                            cfg,
                                            flow.request_id,
                                            chat_id=msg.chat_id,
                                            sender_id=msg.sender_id,
                                        )
                                        or mode_refusal(
                                            flow.request_id,
                                            chat_id=chat_id,
                                            message_id=msg.message_id,
                                        )
                                    )
                                    if refusal is not None:
                                        say(refusal)
                                        return
                                    if flow is not get_ask_question_flow_by_id(
                                        flow.request_id
                                    ) or request_stopping(flow.request_id):
                                        # Gone, or its run was cancelled meanwhile.
                                        say(ANSWERS_NOT_SENT, asks=asked_here)
                                        return
                                    if tap_holding(flow):  # #1922
                                        say(_TAPPED_TEXT, asks=asked_here)
                                        return
                                    if flow.current_index != asked:
                                        # An earlier message answered it.
                                        note_answer(flow.request_id, msg.received_at)
                                        say(_NEW_QUESTION_TEXT, asks=asked_here)
                                        return
                                try:
                                    success = await take_typed_answer(
                                        flow,
                                        text,
                                        at=msg.received_at,
                                        reply_to=MessageRef(
                                            channel_id=chat_id,
                                            message_id=msg.message_id,
                                            thread_id=msg.thread_id,
                                        ),
                                    )
                                except Exception:  # a bare task: it would end the loop
                                    logger.exception("ask_user_question.answer_failed")
                                    success = False
                                if success is None:
                                    tg.start_soon(
                                        partial(
                                            send_next_ask_question_message,
                                            cfg.exec_cfg.transport,
                                            chat_id=chat_id,
                                            user_msg_id=msg.message_id,
                                            thread_id=msg.thread_id,
                                            flow=flow,
                                        )
                                    )
                                else:
                                    say(
                                        _format_answered_echo(
                                            text, secret=secret, question=answered
                                        )
                                        if success
                                        else SECRET_NOT_SENT
                                        if secret
                                        else ANSWERS_NOT_SENT,
                                        asks=asked_here,
                                    )

                            if flow.steer_uuid:
                                # #1850: Codex confirms a steer, which can take
                                # seconds: not on the update loop. The checkpoint
                                # lets the task record the answer and close the
                                # question before the next message is looked at.
                                tg.start_soon(answer_flow, flow)
                                await anyio.lowlevel.checkpoint()
                            else:
                                await answer_flow(flow)
                            return
                        logger.info(
                            "ask_user_question.answering",
                            request_id=ask_req_id,
                            answer_len=len(text),
                        )
                        note_answer(ask_req_id, msg.received_at)
                        if await answer_ask_question(ask_req_id, text):
                            retire_answered_keyboard(ask_req_id)
                            say(
                                _format_answered_echo(
                                    text, secret=secret, question=answered
                                ),
                                asks=asked_here,
                            )
                            return
                        if secret:
                            # Never on as a prompt, as other text goes below.
                            say(SECRET_NOT_SENT, asks=asked_here)
                            return

                # #523: catch `.new`-style leading-dot typos for slash
                # commands and surface a hint instead of dispatching a
                # full agent subprocess (which costs the per-run cold-
                # start of OAuth handshake + MCP catalog probe + preamble
                # injection, then leaves the user to cancel).
                # Only fires for plain text inputs (not voice transcripts
                # or document captions) so user-typed prose like
                # ``.new project idea: ...`` stays out of the heuristic.
                if (
                    not is_voice_transcribed
                    and msg.voice is None
                    and msg.document is None
                ):
                    typo_cmd = parse_dot_typo(
                        text, state.command_ids | state.reserved_chat_commands
                    )
                    if typo_cmd is not None:
                        logger.info(
                            "command.dot_typo.suppressed",
                            chat_id=chat_id,
                            typed=text[:40],
                            command=typo_cmd,
                        )
                        await reply(
                            text=(
                                f"Did you mean `/{typo_cmd}`? "
                                f"(The leading `.` looks like a typo for `/`.)\n\n"
                                f"Re-send with the slash if you meant the command, "
                                f"or rephrase to send to the agent."
                            )
                        )
                        return

                pending = _PendingPrompt(
                    msg=msg,
                    text=text,
                    ambient_context=ambient_context,
                    chat_project=chat_project,
                    topic_key=topic_key,
                    chat_session_key=chat_session_key,
                    reply_ref=reply_ref,
                    reply_id=reply_id,
                    is_voice_transcribed=is_voice_transcribed,
                    forwards=[],
                    followup_override=followup_override,
                    # #1959: a switch may have come through since that was read.
                    settings_pending=settings_pending
                    or _switch_before(msg) is not None,
                    compact_command=not is_voice_transcribed
                    and _is_compact_command(text, state.reserved_commands),
                )
                arrival_order.note_message(chat_id, msg.thread_id)  # #1925
                if reply_id is not None and state.running_tasks.get(
                    MessageRef(channel_id=chat_id, message_id=reply_id)
                ):
                    logger.debug(
                        "forward.prompt.bypass",
                        chat_id=chat_id,
                        thread_id=msg.thread_id,
                        sender_id=msg.sender_id,
                        message_id=msg.message_id,
                        reason="reply_resume",
                    )
                    tg.start_soon(_dispatch_pending_prompt, pending)
                    return
                forward_coalescer.schedule(pending)

            # #377: empty `allowed_user_ids` is now a startup ConfigError
            # (see TelegramTransportSettings._validate_allowed_user_ids_or_optin).
            # The only way to reach this hook with no allowlist is the explicit
            # `allow_any_user = true` opt-in — log it at INFO every boot so the
            # deviation stays visible in journalctl.
            # #1869: in memory before the first message is judged by them.
            if state.chat_prefs is not None:
                await state.chat_prefs.get_engine_override(cfg.chat_id, "claude")
            if state.topic_store is not None:
                await state.topic_store.get_engine_override(cfg.chat_id, 0, "claude")
            tg.start_soon(_warn_role_ids_outside_allowlist, cfg)
            if getattr(cfg, "allow_any_user", False) or not cfg.allowed_user_ids:
                logger.info(
                    "security.allow_any_user",
                    hint="allow_any_user=true is in effect — bot accepts "
                    "commands from any Telegram user. Intended for "
                    "demos/dev only.",
                )

            async def _safe_answer_callback(query_id: str) -> None:
                try:
                    await cfg.bot.answer_callback_query(query_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "callback.answer.failed",
                        error=str(exc),
                        error_type=exc.__class__.__name__,
                        callback_query_id=query_id,
                    )

            # #1285: a voice note is transcribed (up to ~10 min) off the
            # update loop. Later messages in the same chat/topic queue behind
            # it so they keep their order; other chats and button taps don't.
            voice_tails: dict[tuple[int, int | None], anyio.Event] = {}
            tap_ids = itertools.count(-1, -1)  # no message has one of these

            def is_plan_answer_tap(args_text: str) -> bool:
                action = args_text.partition(":")[0]
                return antigravity_plan.answer_index(action) is not None

            async def dispatch_tap(
                cfg: TelegramBridgeConfig,
                tap: TelegramCallbackQuery,
                *args: Any,
                tap_id: int | None,
                **kwargs: Any,
            ) -> None:
                if tap_id is None:
                    await dispatch_callback(cfg, tap, *args, **kwargs)
                    return
                arrival_mode.TAP.set(tap_id)
                _, args_text, thread_id, *_ = args
                answer = (
                    arrival_order.take_answer(
                        tap.chat_id,
                        thread_id,
                        tap.message_id,
                        scheduler.reset_guard(tap.chat_id, thread_id),
                    )
                    if is_plan_answer_tap(args_text)
                    else None
                )
                try:
                    await dispatch_callback(cfg, tap, *args, **kwargs)
                finally:  # a refused tap leaves nothing
                    if answer is not None:
                        arrival_order.done(answer)
                    arrival_mode.started(tap.chat_id, tap_id)

            async def drop_in_line(msg: TelegramIncomingMessage, command: str) -> bool:
                """#1894: ``/cancel`` or ``/new`` (*msg*) doesn't wait for its
                sender's voice notes: they go, with the prompts and files behind
                them, and #1914 the uploads being saved. Commands stay, and so
                does what others sent. Whether one was meant for the bot."""
                in_topic = thread_filter_for(msg)
                dropped = [
                    waiting
                    for waiting in in_line
                    if waiting.msg.chat_id == msg.chat_id
                    and waiting.msg.sender_id == msg.sender_id
                    and (in_topic is None or in_topic(waiting.msg.thread_id))
                    and not waiting.scope.cancel_called
                    and (
                        waiting.upload
                        or waiting.msg.voice is not None
                        or (not waiting.routing and is_prompt(waiting.msg))
                    )
                ]
                for waiting in dropped:
                    waiting.scope.cancel()
                    if waiting.upload:
                        media_group_buffer.drop_late_parts(waiting.msg)
                meant = [
                    w.msg
                    for w in dropped
                    # A /listen on its way: most likely the one that lets it in.
                    if w.upload
                    or settings_barrier.pending_before(
                        w.msg.chat_id, w.msg.message_id, listen=True
                    )
                    or await media_group_buffer.meant([w.msg])
                ]
                if meant:
                    tg.start_soon(
                        partial(
                            make_reply(cfg, meant[0]),
                            text=dropped_notice(len(meant), command=command),
                        )
                    )
                return bool(meant)

            def is_prompt(msg: TelegramIncomingMessage) -> bool:
                """It starts a run, now or later: also a skill or another command
                that is passed on to the engine."""
                command_id, args_text = parse_slash_command(msg.text)
                return (
                    command_id is None
                    or msg.document is not None  # ``/file put``
                    or command_id in ("continue", "at")
                    or split_followup_command(command_id, args_text) is not None
                    or _is_prompt_directive(command_id, state.reserved_commands)
                    or command_id
                    not in state.command_ids
                    | state.reserved_commands
                    | state.reserved_chat_commands
                )

            def announce_settings(
                msg: TelegramIncomingUpdate,
            ) -> Callable[[], None] | None:
                """#1869, #1916: a settings command is known from here on, although
                routing it takes a moment. Call the result once it is routed. A
                tap is registered at once."""
                if not isinstance(msg, TelegramIncomingMessage):
                    return None
                command_id, args_text = parse_slash_command(msg.text)
                if (
                    command_id not in settings_barrier.SETTINGS_COMMANDS
                    or split_followup_command(command_id, args_text) is not None
                ):
                    return None
                return settings_barrier.announce(
                    msg.chat_id, msg.message_id, command_id, args_text
                )

            def route_in_line(msg: TelegramIncomingMessage) -> None:
                scope = (msg.chat_id, msg.thread_id)
                prev = voice_tails.get(scope)
                done = anyio.Event()
                voice_tails[scope] = done
                placed = arrival_order.arrive(*scope)  # #1822
                routed = announce_settings(msg)
                waiting = _InLine(msg)
                in_line.append(waiting)

                async def run() -> None:
                    try:
                        if prev is not None:
                            await prev.wait()
                        with waiting.scope:
                            await anyio.lowlevel.checkpoint_if_cancelled()
                            await route_message(msg, waiting=waiting)
                    finally:
                        in_line.remove(waiting)
                        placed()
                        if routed is not None:
                            routed()
                        done.set()
                        if voice_tails.get(scope) is done:
                            del voice_tails[scope]

                tg.start_soon(run)

            def note_arrival_mode(
                chat_id: int,
                message_id: int,
                topic_key: tuple[int, int] | None,
                *,
                before: int,
            ) -> None:
                """#1869: the modes this message is sent in, in the order of the
                updates. From memory, so a slow disk never holds the loop.
                ``before``: settings commands older than this message id count."""
                now = partial(modes_now, chat_id, topic_key)
                chat, topics = state.chat_prefs, state.topic_store
                known = (
                    topic_key is None or topics is None or topics.known,
                    chat is None or chat.known,
                )

                def modes(engine: EngineId) -> arrival_mode.Modes:
                    own, whole = now(engine)
                    return (
                        own if known[0] else arrival_mode.UNKNOWN,
                        whole if known[1] else arrival_mode.UNKNOWN,
                    )

                arrival_mode.note_arrival(
                    chat_id,
                    message_id,
                    {engine: modes(engine) for engine in PERMISSION_MODE_ALLOWS},
                    thread_id=topic_key[1] if topic_key is not None else None,
                    awaiting=settings_barrier.commands_before(chat_id, before),
                    now=now,
                )

            async def route_update(update: TelegramIncomingUpdate) -> None:
                current_allowed = frozenset(cfg.allowed_user_ids)
                if current_allowed:
                    sender_id = update.sender_id
                    if sender_id is None or sender_id not in current_allowed:
                        logger.debug(
                            "update.ignored",
                            reason="sender_not_allowed",
                            chat_id=update.chat_id,
                            sender_id=sender_id,
                        )
                        return
                if update.update_id is not None:
                    update_id = update.update_id
                    if update_id in state.seen_update_ids:
                        logger.debug(
                            "update.ignored",
                            reason="duplicate_update",
                            update_id=update_id,
                            chat_id=update.chat_id,
                            sender_id=update.sender_id,
                        )
                        return
                    state.seen_update_ids.add(update_id)
                    state.seen_update_order.append(update_id)
                    if len(state.seen_update_order) > _SEEN_UPDATES_LIMIT:
                        oldest_update_id = state.seen_update_order.popleft()
                        state.seen_update_ids.discard(oldest_update_id)
                elif isinstance(update, TelegramIncomingMessage):
                    key = (update.chat_id, update.message_id)
                    if key in state.seen_message_keys:
                        logger.debug(
                            "update.ignored",
                            reason="duplicate_message",
                            chat_id=update.chat_id,
                            message_id=update.message_id,
                            sender_id=update.sender_id,
                        )
                        return
                    state.seen_message_keys.add(key)
                    state.seen_messages_order.append(key)
                    if len(state.seen_messages_order) > _SEEN_MESSAGES_LIMIT:
                        oldest = state.seen_messages_order.popleft()
                        state.seen_message_keys.discard(oldest)
                if (
                    isinstance(update, TelegramIncomingMessage)
                    and not update.is_private  # no other bot can get it there
                    and addressed_to_other_bot(update.text, state.bot_username)
                ):
                    # #1590: `/cmd@other_bot` (commands, /cancel, directives).
                    logger.debug(
                        "update.ignored",
                        reason="other_bot_command",
                        chat_id=update.chat_id,
                        sender_id=update.sender_id,
                    )
                    return
                if isinstance(update, TelegramIncomingMessage):
                    note_arrival_mode(  # #1869: before any await
                        update.chat_id,
                        update.message_id,
                        resolve_topic_key(update),
                        before=update.message_id,
                    )
                    # #388: remember who sent it, so a run it starts knows
                    # its originator (approval_originator_only).
                    note_message_sender(
                        update.chat_id, update.message_id, update.sender_id
                    )
                    # #1583: only this bot's own message may route a reply.
                    if update.reply_to_text is not None and reply_is_from_self(
                        update, cfg.bot_id
                    ):
                        update = replace(
                            update,
                            reply_to_is_self=True,
                            hidden_context_line=await hidden_context_line(update),
                        )
                if isinstance(update, TelegramCallbackQuery):
                    if update.data == CANCEL_CALLBACK_DATA:
                        tg.start_soon(
                            handle_callback_cancel,
                            cfg,
                            update,
                            state.running_tasks,
                            scheduler,
                        )
                    elif (update.data or "").startswith(
                        held_jobs.RUN_HELD_CALLBACK_PREFIX
                    ):
                        tg.start_soon(held_jobs.handle_run_held, cfg, update, scheduler)
                    elif is_run_anyway_callback(update.data):
                        # #896: one-shot "Run anyway" past the daily budget.
                        tg.start_soon(handle_budget_run_callback, cfg, update)
                    elif update.data:
                        # Route callback to command backend if registered
                        cb_command_id, cb_args_text = parse_callback_data(update.data)
                        if cb_command_id not in state.command_ids:
                            refresh_commands()
                        if cb_command_id in state.command_ids:
                            # #1753: the topic the button is in, if any.
                            cb_message = (update.raw or {}).get("message") or {}
                            cb_thread_id: int | None = (
                                cb_message.get("message_thread_id")
                                if cb_message.get("is_topic_message")
                                else None
                            )
                            # #1330: only where a message would use it too.
                            cb_topic_key = callback_topic_key(
                                update.chat_id, cb_thread_id
                            )
                            cb_stateful_mode = cb_topic_key is not None
                            tap_id: int | None = None
                            if cb_command_id == "agy_plan":
                                # #1922: as a typed answer, but it only counts
                                # once the tap has the card (``adopt_tap``).
                                # #1962: Approve goes by the mode at the tap too.
                                # Its run is in the card's topic, which Telegram
                                # leaves out of some taps.
                                tap_id = next(tap_ids)
                                card = antigravity_plan.peek(
                                    cb_args_text.partition(":")[2], update.chat_id
                                )
                                note_arrival_mode(
                                    update.chat_id,
                                    tap_id,
                                    topic_of(update.chat_id, card.thread_id)
                                    if card is not None
                                    else cb_topic_key,
                                    before=sys.maxsize,
                                )
                            note_answer_tap(
                                cb_command_id,
                                cb_args_text,
                                update.chat_id,
                                update.received_at,
                            )
                            # #1265: a settings tap (/config pages) holds the
                            # prompts sent after its menu until it lands.
                            (
                                settings_barrier.Guarded(
                                    tg,
                                    update.chat_id,
                                    update.message_id,
                                    command=cb_command_id,
                                    args=cb_args_text,
                                )
                                if cb_command_id in settings_barrier.SETTINGS_COMMANDS
                                else tg
                            ).start_soon(
                                # #997: a tap sees the context the command
                                # that drew the button saw (/browse root).
                                partial(
                                    dispatch_tap,
                                    tap_id=tap_id,
                                    ambient_context_resolver=partial(
                                        callback_ambient_context,
                                        update.chat_id,
                                        cb_topic_key,
                                    ),
                                ),
                                cfg,
                                update,
                                cb_command_id,
                                cb_args_text,
                                cb_thread_id,
                                state.running_tasks,
                                scheduler,
                                wrap_on_thread_known(
                                    scheduler.note_thread_known,
                                    cb_topic_key,
                                    None,  # No chat session key for callbacks
                                    superseded=scheduler.reset_guard(
                                        update.chat_id, cb_thread_id
                                    ),
                                ),
                                cb_stateful_mode,
                                None,  # No engine override for callbacks
                                update.callback_query_id,
                            )
                        else:
                            tg.start_soon(
                                _safe_answer_callback, update.callback_query_id
                            )
                    else:
                        tg.start_soon(
                            _safe_answer_callback,
                            update.callback_query_id,
                        )
                    return
                if (
                    update.voice is not None
                    or (update.chat_id, update.thread_id) in voice_tails
                    # #1875: a /listen sent before it decides whether it counts.
                    or (
                        settings_barrier.pending_before(
                            update.chat_id, update.message_id, listen=True
                        )
                        and not is_for_bot(update)
                    )
                    or (in_line and stop_command(update) is not None)  # #1914
                ):
                    # #1872: an album from before the voice note doesn't wait.
                    drop_albums(update)
                    command = stop_command(update)
                    if command is None:
                        route_in_line(update)
                        return
                    # #1894: at once, also with a voice note being transcribed.
                    if drops_waiting(update, command):
                        dropped = await drop_in_line(update, command)
                        await route_message(update, dropped_in_line=dropped)
                        return
                await route_message(update)

            async for update in poller_fn(cfg):
                routed = announce_settings(update)
                placed: Callable[[], None] | None = None
                if isinstance(update, TelegramIncomingMessage) and is_prompt(update):
                    # #1925: waits from here on, not only once it is routed.
                    placed = arrival_order.arrive(update.chat_id, update.thread_id)
                try:
                    await route_update(update)
                finally:
                    if placed is not None:
                        placed()
                    if routed is not None:
                        routed()

            # Poller exhausted (tests / finite pollers) — yield
            # several times so pending start_soon chains (forward
            # dispatch → resolve → run_engine) register in
            # running_tasks, then wait for them to complete before
            # triggering shutdown so _drain_and_exit() can exit.
            # #775: 50, not 10 — the dispatch chain now also resolves the
            # follow-up mode (chat/topic prefs reads) before queueing.
            while voice_tails:  # #1285: voice notes still transcribing
                await next(iter(voice_tails.values())).wait()
            for _ in range(50):
                await anyio.lowlevel.checkpoint()
            while uploads_in_flight:  # #1298: uploads still saving
                await next(iter(uploads_in_flight)).wait()
            # #1298: a queued resume's worker counts too — its run looks up
            # the cwd in a worker thread before it reaches running_tasks.
            while state.running_tasks or not scheduler.is_idle():
                await sleep(0.1)
            request_shutdown()
    finally:
        _signal.signal(_signal.SIGTERM, _prev_sigterm)
        _signal.signal(_signal.SIGINT, _prev_sigint)
        logger.debug("signal.handler.restored", signals=["SIGTERM", "SIGINT"])
        reset_shutdown()
        # #559: give queued outbox sends (e.g. an agent's final message after a
        # self-restart) a bounded chance to flush before close() drops them.
        _flush_outbox = getattr(cfg.exec_cfg.transport, "flush_outbox", None)
        if _flush_outbox is not None:
            try:
                await _flush_outbox(timeout=5.0)
            except Exception:  # noqa: BLE001 — never let cleanup raise
                logger.warning("shutdown.flush_outbox.failed", exc_info=True)
        await cfg.exec_cfg.transport.close()
