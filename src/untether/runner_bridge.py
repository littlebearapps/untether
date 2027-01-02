from __future__ import annotations

import contextlib
import dataclasses
import functools
import os
import re
import signal as _signal
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

import anyio

from . import arrival_mode
from .antigravity import config_hold
from .background_status import (
    CONTINUED_SUFFIX,
    FOLDABLE_REASONS,
    BackgroundStatusManager,
    count_substantive_actions,
    escape_markdown,
    format_tokens,
    is_collection_action,
    live_shown,
    register_live_count_source,
    render_background_block,
    task_label,
    unregister_live_count_source,
    wake_fold_decision,
)
from .context import RunContext, unattended_trigger
from .error_hints import CLI_EXIT_HINT as _CLI_EXIT_HINT
from .error_hints import FALLBACK_HINT
from .error_hints import SESSION_NOT_FOUND_HINT as _SESSION_NOT_FOUND_HINT
from .error_hints import SESSION_NOT_LOADED_HINT as _SESSION_NOT_LOADED_HINT
from .error_hints import SESSION_OTHER_PROJECT_HINT as _SESSION_OTHER_PROJECT_HINT
from .error_hints import codex_error_info_hint as _codex_error_info_hint
from .error_hints import get_error_hint as _get_error_hint
from .events import EventFactory
from .interactive.buttons import CONTROL_CALLBACK_PREFIXES
from .interactive.registry import _REQUEST_TO_SESSION, RUN_STOP, bind_request_stop
from .live_sessions import live_backend, record_session_owner, wait_closing_exited
from .logging import bind_run_context, get_logger
from .markdown import (
    _short_model_name,
    first_line,
    format_meta_line,
    render_event_cli,
    title_markdown,
)
from .model import (
    TURN_COMPLETE_MARKER,
    ActionEvent,
    CompletedEvent,
    ResumeToken,
    StartedEvent,
    TurnEvent,
    UntetherEvent,
)
from .orphan_approvals import OrphanApprovalSurface
from .presenter import Presenter
from .progress import (
    ActionState,
    ProgressState,
    ProgressTracker,
    close_open_actions,
    keyboard_action,
    keyboard_actions,
)
from .runner import (
    _APPROVAL_PENDING_REFIRE_S,
    ERROR_EXPLAINED_KEY,
    PRESPAWN_BUTTONS_KEY,
    RETIRED_CARDS_KEY,
    Runner,
    RunStreamHandle,
    _sanitise_stderr,
    hold_over_retry,
    note_pending_retire,
    note_review_card_ref,
    pop_pending_retire,
    pop_review_card_ref,
    prespawn_blocked_reason,
    reset_run_stream_handle,
    retired_cards,
    review_card,
    set_run_stream_handle,
)
from .session_costs import RUN_TOKENS_KEY, token_counts, usage_scope
from .session_quarantine import QuarantineStore, get_quarantine_store
from .transport import (
    ChannelId,
    MessageId,
    MessageRef,
    RenderedMessage,
    SendOptions,
    ThreadId,
    Transport,
    message_kind,
)
from .utils import engine_argv
from .utils.error_display import (
    redact_error_secrets,
    redact_marked_up_secrets,
    redact_url_secrets,
)

logger = get_logger(__name__)


@dataclass
class _StuckAfterToolResultState:
    """Per-episode state for the stuck-after-tool_result detector (#322).

    Created on first detection; reset when the stream emits any event (which
    clears `_stuck_state` in on_event). Tracks whether Tier 2 adapter-kill
    recovery has been attempted and whether Tier 3 final cancel fired.
    """

    first_detected_at: float
    recovery_attempted: bool = False
    recovery_attempted_at: float = 0.0
    cancelled: bool = False


# Child-process cmdline substrings that identify MCP adapter subprocesses
# we're willing to SIGTERM during Tier 2 recovery.  `mcp-remote` (geelen's
# npm bridge) is the specific adapter implicated in #322; other
# `@modelcontextprotocol/*` stdio bridges share the same failure mode.
_MCP_ADAPTER_CMDLINE_HINTS = ("mcp-remote", "@modelcontextprotocol")


def _model_log_fields(meta: dict[str, Any] | None) -> dict[str, object]:
    """#695: resolved model as loggable fields, or ``{}`` when unknown.

    The model lives only in ``StartedEvent.meta``, which until now was
    consumed for rendering and never logged — so a footer regression like
    #688 (``claude-opus-5[1m]`` shortening to a bare ``opus``, silently
    dropping the 1M-context marker) was invisible to log-side auditing and
    to the log-only ``untether-issue-watcher``.

    Both halves are logged deliberately: ``model`` is the raw ID from the
    engine, ``model_display`` is the *same string the footer renders*, taken
    from ``_short_model_name`` rather than re-derived, so the pair makes a
    shortener regression self-evident from logs alone.

    Returns an empty dict rather than ``model=None`` when meta carries no
    model — some engines ship it late (pi sends the model from
    ``message_end`` via a supplementary ``StartedEvent``, per
    ``.claude/rules/runner-development.md``), and an absent key reads as
    "not reported" where ``None`` reads as "reported as nothing".
    """
    model = (meta or {}).get("model")
    if not isinstance(model, str) or not model:
        return {}
    return {"model": model, "model_display": _short_model_name(model)}


def _engine_hook(runner: Any, name: str) -> Any:
    """An engine's own optional method, also through the executor's wrappers (no
    resume line, a reasoning warning), which pass on only the ``Runner`` API."""
    while (inner := getattr(runner, "runner", None)) is not None:
        runner = inner
    return getattr(runner, name, None)


def _passed_model(runner: Any) -> str | None:
    """#1155: the model this run hands the engine — the chat/topic override
    (run options), else the runner's configured ``model`` — or None when
    Untether passes none and the engine decides."""
    from .runners.run_options import get_run_options

    run_options = get_run_options()
    if run_options is not None and run_options.model:
        return run_options.model
    model = getattr(runner, "model", None)
    return model if isinstance(model, str) and model else None


def _passed_mode(runner: Any) -> str | None:
    """#1529: the permission-mode footer label from the runner's optional
    ``permission_mode_label()`` hook, or None when it has none."""
    hook = getattr(runner, "permission_mode_label", None)
    label = hook() if callable(hook) else None
    return label if isinstance(label, str) and label else None


# ---------------------------------------------------------------------------
# Ephemeral message registry
# ---------------------------------------------------------------------------
# Callback handlers (e.g. approve/deny) can register messages here so that
# ProgressEdits.delete_ephemeral() cleans them up when the run finishes.
# Keyed by (channel_id, progress_message_id).

_EPHEMERAL_MSGS: dict[tuple[ChannelId, MessageId], list[MessageRef]] = {}

# #203: companion timestamp map so stale entries from crashed/abnormally-
# exited runs can be swept after _REGISTRY_TTL_SECONDS.  Kept parallel to
# avoid changing the value shape consumed by read paths.
_EPHEMERAL_MSGS_TS: dict[tuple[ChannelId, MessageId], float] = {}

_REGISTRY_TTL_SECONDS = 3600.0  # 1 hour


def register_ephemeral_message(
    channel_id: ChannelId,
    anchor_message_id: MessageId,
    ref: MessageRef,
) -> None:
    """Register a message for deletion when the anchored run finishes."""
    import time as _time

    key = (channel_id, anchor_message_id)
    _EPHEMERAL_MSGS.setdefault(key, []).append(ref)
    _EPHEMERAL_MSGS_TS[key] = _time.monotonic()


# ---------------------------------------------------------------------------
# #709: AskUserQuestion tracked-action registry
# ---------------------------------------------------------------------------
# Two writers own the progress message and only one of them had state. The
# ``aq`` callback handler advances a multi-question flow by editing the
# message directly, but the ProgressTracker still held the AskUserQuestion
# control action with its INTERCEPT-time title and keyboard — so the next
# heartbeat re-render regenerated the message from that unchanged model and
# clobbered the edit, showing Q1's text and Q1's option labels while Q2 was
# outstanding. This registry lets the handler advance the model too.
#
# Keyed by request_id (which the flow already carries). Same TTL sweep as the
# other run-scoped registries above.

_ASK_ACTION_MODEL: dict[str, tuple[ProgressTracker, str]] = {}
_ASK_ACTION_MODEL_TS: dict[str, float] = {}


def register_ask_action_model(
    request_id: str, tracker: ProgressTracker, action_id: str
) -> None:
    """Record which tracked action renders *request_id*'s question."""
    import time as _time

    _ASK_ACTION_MODEL[request_id] = (tracker, action_id)
    _ASK_ACTION_MODEL_TS[request_id] = _time.monotonic()


def advance_ask_action_model(
    request_id: str,
    *,
    title: str | None,
    buttons: list[list[dict[str, str]]] | None,
) -> bool:
    """Point the tracked action at the flow's CURRENT question (``title=None``
    keeps the one it has).

    ``buttons=None`` clears the keyboard from the model — used when the flow
    is answered, so the renderer's newest-first keyboard scan (#683) stops
    finding this action instead of the handler racing an edit against it.
    """
    entry = _ASK_ACTION_MODEL.get(request_id)
    if entry is None:
        return False
    tracker, action_id = entry
    detail = dict(tracker.action_detail(action_id) or {})
    if buttons is None:
        detail.pop("inline_keyboard", None)
    else:
        detail["inline_keyboard"] = {"buttons": buttons}
    detail["literal_title"] = True  # the agent's own text
    if not tracker.update_action(action_id, title=title, detail=detail):
        return False
    if (card := _KEYBOARD_ACTIONS.get(request_id)) is not None:
        # #1817: the card's buttons are the old question's until it repaints.
        card[0]._bump_heartbeat()
    return True


def clear_ask_action_model(request_id: str) -> None:
    _ASK_ACTION_MODEL.pop(request_id, None)
    _ASK_ACTION_MODEL_TS.pop(request_id, None)


# #1820: question messages sent after a typed answer (request id -> messages
# and their HTML text), so their buttons go once that question is over.
_QUESTION_MESSAGES: dict[str, list[tuple[Transport, MessageRef, str]]] = {}

QUESTION_NOTED = "✅ Answer noted"
QUESTION_DONE = "✅ Answered"
QUESTION_NOT_SENT = "❌ Not delivered: the session may have ended. Send your answer as a normal message."
# Codex's secret questions: as a normal message the value would be a prompt.
SECRET_NOT_SENT = "❌ Not delivered: the session may have ended. Don't send it as a normal message: Codex has to ask for it again."
QUESTION_CLOSED = "⏹️ No longer needed"


def note_question_message(
    request_id: str, transport: Transport, ref: MessageRef, html_text: str
) -> None:
    _QUESTION_MESSAGES.setdefault(request_id, []).append((transport, ref, html_text))


async def close_question_messages(
    request_id: str,
    outcome: str,
    *,
    keep: MessageRef | None = None,
    keep_text: str = "",
) -> None:
    """Take the buttons off *request_id*'s own question messages (#1820).
    ``keep``: the tapped message, which its handler edits to ``keep_text``."""
    for transport, ref, text in _QUESTION_MESSAGES.pop(request_id, []):
        if ref == keep:
            note_question_message(request_id, transport, ref, keep_text)
            continue
        try:
            with message_kind("keyboard"):
                await transport.edit(
                    ref=ref,
                    message=RenderedMessage(
                        text=f"{text}\n\n{outcome}",
                        extra={
                            "parse_mode": "HTML",
                            "reply_markup": {"inline_keyboard": []},
                        },
                    ),
                    wait=False,
                )
        except Exception:  # noqa: BLE001 — a stale button is refused anyway
            logger.debug("question_message.close_failed", exc_info=True)


def asking_session_is(request_id: str, session_id: str) -> bool:
    """#1827: *request_id* was asked in the engine session *session_id*. The
    card's session first: Antigravity's registry key isn't the conversation."""
    card = _KEYBOARD_ACTIONS.get(request_id)
    resume = card[0].tracker.resume if card is not None else None
    if resume is not None:
        return resume.value == session_id
    key = _REQUEST_TO_SESSION.get(request_id) or ""
    return key.rpartition(":")[2] == session_id


# ---------------------------------------------------------------------------
# #1411: answered-request keyboard registry
# ---------------------------------------------------------------------------
# The runner's #229 reconcile drops an answered request's keyboard only when
# the CLI sends its next frame — seconds later, or (after a Deny) not before
# the final. The tap handler retires it in the model instead (the #709
# pattern: a separate edit would be repainted by the next heartbeat).

_KEYBOARD_ACTIONS: dict[str, tuple[ProgressEdits, str]] = {}
_KEYBOARD_ACTIONS_TS: dict[str, float] = {}


def retire_answered_keyboard(request_id: str) -> bool:
    """Drop *request_id*'s buttons from its progress card now and repaint.

    The next request's buttons (if any) take their place at once. False when
    the request has no tracked keyboard (already retired, or not rendered by
    a progress card)."""
    _KEYBOARD_ACTIONS_TS.pop(request_id, None)
    entry = _KEYBOARD_ACTIONS.pop(request_id, None)
    if entry is None:
        return False
    edits, action_id = entry
    detail = edits.tracker.action_detail(action_id)
    if not detail or "inline_keyboard" not in detail:
        return False
    stripped = {k: v for k, v in detail.items() if k != "inline_keyboard"}
    # #1823: an answered request gives its room to the next one at once.
    title = first_line(edits.tracker.action_title(action_id) or "")
    if not edits.tracker.update_action(action_id, title=title, detail=stripped):
        return False
    edits._bump_heartbeat()
    logger.info(
        "progress_edits.keyboard_retired",
        request_id=request_id,
        action_id=action_id,
    )
    return True


# Outline message cleanup registry.
# Maps session_id → (transport, list of outline refs).
# Populated by ProgressEdits._send_outline(), consumed by
# delete_outline_messages() which the callback handler calls.

_OUTLINE_REGISTRY: dict[str, tuple[Any, list[MessageRef]]] = {}
# #203: companion timestamp map (see _EPHEMERAL_MSGS_TS).
_OUTLINE_REGISTRY_TS: dict[str, float] = {}


# #1835: a part of the plan didn't reach the chat.
OUTLINE_INCOMPLETE_TEXT = (
    "⚠️ Part of this plan couldn't be shown, so it can't be approved here. Tap "
    "Let's discuss, then send a message asking Claude to show it again."
)


def _without_approve(keyboard: dict[str, Any] | None) -> dict[str, Any] | None:
    if keyboard is None:
        return None
    rows = [
        [b for b in row if ":approve:" not in str(b.get("callback_data"))]
        for row in keyboard["inline_keyboard"]
    ]
    return {"inline_keyboard": [row for row in rows if row]}


def register_outline_cleanup(
    session_id: str,
    transport: Any,
    refs: list[MessageRef],
) -> None:
    """Register outline refs for a session so the callback handler can delete them."""
    import time as _time

    _OUTLINE_REGISTRY[session_id] = (transport, refs)
    _OUTLINE_REGISTRY_TS[session_id] = _time.monotonic()


async def delete_outline_messages(session_id: str) -> None:
    """Delete outline messages for a session.  Called from callback handler.

    Also clears the shared refs list so ProgressEdits detects the cleanup
    and removes the stale keyboard on its next render cycle.
    """
    entry = _OUTLINE_REGISTRY.pop(session_id, None)
    _OUTLINE_REGISTRY_TS.pop(session_id, None)
    if entry is None:
        return
    transport, shared = entry
    # Emptied before the first await: a newer outline's messages join the same
    # list while these are being deleted, and must stay.
    refs = list(shared)
    shared.clear()
    for ref in refs:
        try:
            with message_kind("outline"):
                await transport.delete(ref=ref)
        except Exception:  # noqa: BLE001
            logger.warning("outline_cleanup.delete_failed", exc_info=True)


def sweep_stale_registries(now: float | None = None) -> int:
    """Drop ephemeral/outline entries older than _REGISTRY_TTL_SECONDS.

    Runs in-process every time any ProgressEdits._stall_monitor tick fires
    (via the caller) — handles the case where a run crashes or exits
    abnormally without the usual delete_ephemeral/delete_outline_messages
    cleanup path firing.  Returns the number of entries pruned.  #203.
    """
    import time as _time

    if now is None:
        now = _time.monotonic()

    pruned = 0
    for key, ts in list(_EPHEMERAL_MSGS_TS.items()):
        if now - ts > _REGISTRY_TTL_SECONDS:
            _EPHEMERAL_MSGS.pop(key, None)
            _EPHEMERAL_MSGS_TS.pop(key, None)
            pruned += 1
    for sid, ts in list(_OUTLINE_REGISTRY_TS.items()):
        if now - ts > _REGISTRY_TTL_SECONDS:
            _OUTLINE_REGISTRY.pop(sid, None)
            _OUTLINE_REGISTRY_TS.pop(sid, None)
            pruned += 1
    for rid, ts in list(_ASK_ACTION_MODEL_TS.items()):
        if rid in _REQUEST_TO_SESSION:
            _ASK_ACTION_MODEL_TS[rid] = now  # still waiting: its card is in use
        elif now - ts > _REGISTRY_TTL_SECONDS:
            _ASK_ACTION_MODEL.pop(rid, None)
            _ASK_ACTION_MODEL_TS.pop(rid, None)
            _QUESTION_MESSAGES.pop(rid, None)
            pruned += 1
    for rid, ts in list(_KEYBOARD_ACTIONS_TS.items()):
        if rid in _REQUEST_TO_SESSION:
            _KEYBOARD_ACTIONS_TS[rid] = now  # still waiting: its card is in use
        elif now - ts > _REGISTRY_TTL_SECONDS:
            _KEYBOARD_ACTIONS.pop(rid, None)
            _KEYBOARD_ACTIONS_TS.pop(rid, None)
            pruned += 1
    if pruned:
        logger.info("runner_bridge.registries_swept", pruned=pruned)
    return pruned


# #684: callback-data prefixes of buttons that can answer a control request
# (approval / plan buttons, question options); #960: owned by
# ``interactive.buttons``.
_CONTROL_CALLBACK_PREFIXES = CONTROL_CALLBACK_PREFIXES


def control_callbacks_in(rendered: RenderedMessage | None) -> frozenset[str]:
    """callback_data of every ``claude_control:`` / ``aq:`` / ``ia:`` button
    on a rendered message (#684). The cancel row and other buttons are
    ignored."""
    if rendered is None:
        return frozenset()
    markup = rendered.extra.get("reply_markup")
    rows = markup.get("inline_keyboard") if isinstance(markup, dict) else None
    if not isinstance(rows, list):
        return frozenset()
    found: set[str] = set()
    for row in rows:
        if not isinstance(row, list):
            continue
        for button in row:
            data = button.get("callback_data") if isinstance(button, dict) else None
            if isinstance(data, str) and data.startswith(_CONTROL_CALLBACK_PREFIXES):
                found.add(data)
    return frozenset(found)


def build_control_surface_probe(
    edits: ProgressEdits, turn_router: Any
) -> Callable[[], frozenset[str]]:
    """#684: a probe for the control buttons the user can see right now —
    turn 1's progress message (until the run's result), the open follow-up /
    wake turn's progress message (``turn_router.current``), and ``"outline"``
    while an outline message is up (the Pause & Outline Approve/Deny keyboard
    lives there, not on the progress message; bound to the message's
    lifetime, not the TTL-swept ``_OUTLINE_REGISTRY``)."""

    def _probe() -> frozenset[str]:
        callbacks: set[str] = set()
        engine_state = getattr(edits.stream, "engine_state", None)
        if not getattr(engine_state, "completed_turns", 0):
            callbacks |= control_callbacks_in(edits.last_rendered)
        current = getattr(turn_router, "current", None)
        turn_edits = getattr(current, "edits", None)
        if turn_edits is not None:
            callbacks |= control_callbacks_in(turn_edits.last_rendered)
        # #929: buttons on the standalone approval messages count too.
        if edits.orphan_approvals is not None:
            callbacks |= edits.orphan_approvals.callbacks()
        if edits.has_outline_messages or (
            turn_edits is not None and turn_edits.has_outline_messages
        ):
            callbacks.add("outline")
        return frozenset(callbacks)

    return _probe


# ---------------------------------------------------------------------------
# Progress message persistence (orphan cleanup across restarts)
# ---------------------------------------------------------------------------

_PROGRESS_PERSISTENCE_PATH: Path | None = None


def set_progress_persistence_path(path: Path | None) -> None:
    """Set the path for progress message persistence (called from loop.py)."""
    global _PROGRESS_PERSISTENCE_PATH
    _PROGRESS_PERSISTENCE_PATH = path


# Usage alert thresholds (percentage of 5h window)
_USAGE_WARN_PCT = 70
_USAGE_CRITICAL_PCT = 90


def _load_footer_settings():
    """Load footer settings from config, returning defaults if unavailable."""
    try:
        from .settings import FooterSettings, load_settings_if_exists

        result = load_settings_if_exists()
        if result is None:
            return FooterSettings()
        settings, _ = result
        return settings.footer
    except Exception:  # noqa: BLE001
        logger.warning("footer_settings.load_failed", exc_info=True)
        from .settings import FooterSettings

        return FooterSettings()


def _show_info_line() -> bool:
    """#243: whether this run's cards carry the 🏷 line: the chat's override,
    else ``[footer] show_info_line``."""
    from .runners.run_options import get_run_options

    run_options = get_run_options()
    if run_options is not None and run_options.show_info_line is not None:
        return run_options.show_info_line
    return _load_footer_settings().show_info_line


def _card_snapshot(
    tracker: ProgressTracker,
    *,
    resume_formatter: Callable[[ResumeToken], str] | None,
    context_line: str | None,
    meta_formatter: Callable[[dict[str, Any]], str | None] | None = format_meta_line,
) -> ProgressState:
    """What a run's progress, final, error or cancelled card shows. Only the
    🏷 line's two parts can be hidden: a warning in its mode label gets a line
    of its own, others are action rows or footer lines already."""
    if _show_info_line():
        return tracker.snapshot(
            resume_formatter=resume_formatter,
            context_line=context_line,
            meta_formatter=meta_formatter,
        )
    return replace(
        tracker.snapshot(resume_formatter=resume_formatter),
        warning_line=(tracker.meta or {}).get("modeWarning"),
    )


def _load_watchdog_settings():
    """Load watchdog settings from config, returning None if unavailable."""
    try:
        from .settings import load_settings_if_exists

        result = load_settings_if_exists()
        if result is None:
            return None
        settings, _ = result
        return settings.watchdog
    except Exception:  # noqa: BLE001
        logger.warning("watchdog_settings.load_failed", exc_info=True)
        return None


def _load_progress_settings():
    """Load progress settings from config, returning defaults if unavailable.

    Read fresh per-run by ``handle_message`` so edits to ``[progress]`` in
    ``untether.toml`` apply on the next run without restarting the bot
    (#269). Sibling of ``_load_footer_settings`` / ``_load_watchdog_settings``.
    """
    from .settings import ProgressSettings

    try:
        from .settings import load_settings_if_exists

        result = load_settings_if_exists()
        if result is None:
            return ProgressSettings()
        settings, _ = result
        return settings.progress
    except Exception:  # noqa: BLE001
        logger.warning("progress_settings.load_failed", exc_info=True)
        return ProgressSettings()


def _load_auto_continue_settings():
    """Load auto-continue settings from config, returning defaults if unavailable."""
    try:
        from .settings import AutoContinueSettings, load_settings_if_exists

        result = load_settings_if_exists()
        if result is None:
            return AutoContinueSettings()
        settings, _ = result
        return settings.auto_continue
    except Exception:  # noqa: BLE001
        logger.warning("auto_continue_settings.load_failed", exc_info=True)
        from .settings import AutoContinueSettings

        return AutoContinueSettings()


def _load_outbox_settings(cfg: ExecBridgeConfig) -> Any | None:
    """#924: the outbox settings to use for THIS delivery (hot-reload).

    ``cfg.outbox_config`` is frozen at startup (``telegram/backend.py``) and
    ``TelegramBridgeConfig.update_from`` never refreshes it, so every
    ``outbox_*`` edit used to need a restart. Read per delivery instead,
    following ``_load_auto_continue_settings`` (cheap: #506 parse cache).

    - ``None`` when the outbox wasn't enabled at startup (no send callable —
      turning ``files.enabled`` on still needs a restart) or is now disabled
      in the live config;
    - the frozen ``cfg.outbox_config`` when no config file is loadable (tests,
      API users) **or the file doesn't parse** (amendment 3: a half-edited
      toml must not silently swap in hard defaults mid-run);
    - otherwise the live ``[transports.telegram.files]``.
    """
    frozen = cfg.outbox_config
    if cfg.send_file is None or frozen is None:
        return None
    try:
        from .settings import load_settings_if_exists

        result = load_settings_if_exists()
    except Exception:  # noqa: BLE001
        logger.warning("outbox_settings.load_failed", exc_info=True)
        return frozen
    if result is None:
        return frozen
    settings, _ = result
    try:
        files = settings.transports.telegram.files
    except AttributeError:
        return frozen
    if not (files.enabled and files.outbox_enabled):
        return None
    return files


def _is_signal_death(rc: int | None) -> bool:
    """Return True if the return code indicates the process was killed by a signal.

    rc=143 (SIGTERM/128+15), rc=137 (SIGKILL/128+9), or negative values
    (Python's representation of signal death, e.g. -9 for SIGKILL).
    """
    if rc is None:
        return False
    if rc < 0:
        return True  # negative = killed by signal (Python convention)
    return rc > 128  # 128+N = killed by signal N (shell convention)


def _should_auto_continue(
    *,
    last_event_type: str | None,
    engine: str,
    cancelled: bool,
    resume_value: str | None,
    auto_continued_count: int,
    max_retries: int,
    proc_returncode: int | None = None,
    saw_result: bool = False,
) -> bool:
    """Detect a Claude Code run that exited without processing its tool results.

    Returns True when the last raw JSONL event was a tool_result ("user"),
    meaning Claude never got a turn to process the results before the CLI
    exited, and the exit was clean.

    #568 — this is deliberately a **symptom-based** predicate, not an
    issue-identity one. It mitigates two upstream defects at once:
    claude-code#34142 (assistant continuation skipped after tool_result;
    CLOSED/COMPLETED upstream) and claude-code#30333 (ResultMessage never
    emitted with background subagents; CLOSED/NOT_PLANNED — permanent).
    The retirement audit asked to drop the #34142 half and keep the #30333
    half, but at this decision point the subprocess has already exited and
    the two are observationally identical: a `result` frame would exclude
    the predicate entirely rather than discriminate, and `background_observed`
    correlates with #30333 without being sound (it also fires for Monitor,
    background Bash, ScheduleWakeup and RemoteTrigger). Gating on it would
    silently drop recovery for a defect upstream has declined to fix, so the
    mitigation is KEPT and the relevant fields are logged on
    `session.auto_continue` instead, to build the evidence a future
    narrowing would need. Do not re-introduce issue-number branching here
    without a discriminator with measured false-positive/negative rates.

    #640 — requires a clean `rc == 0`. Signal deaths (SIGTERM/SIGKILL from
    earlyoom, the OOM killer, or Untether's own post-result limbo teardown)
    and ordinary failures must never be auto-resumed. `None` stays eligible
    only as a fail-open for engines/paths that do not thread a return code;
    for Claude it is now always populated (`runners/claude.py`, run_impl).
    14 days of fleet data showed 47/49 auto-continues at rc=0 and 2 at
    rc=143 — the latter being exactly the leak this gate now closes.

    #716 — the ``a result frame would exclude the predicate entirely``
    claim above was **assumed, never enforced**. It reads
    ``last_event_type``, a running value that records the last frame seen
    rather than whether the run reached its result, and the two come apart:
    106 healthy (``ok=True``, uncancelled) Claude runs on nsd logged
    ``last_event_type=user``, satisfying every gate here. Nothing but the
    caller's ``final_delivery["sent"]`` check stopped a salvage re-spawn of
    a finished run.

    The claim is now enforced by ``saw_result``, a monotonic per-run latch
    set when a ``result`` frame is parsed. That is the sound
    discriminator for this predicate: neither upstream defect emits a
    ``result`` at all (claude-code#34142 skips the assistant continuation
    after a tool_result; #30333 never emits ResultMessage with background
    subagents), so gating on it preserves both mitigations exactly while
    excluding runs that finished.

    Note what this does NOT claim: the trailing-frame mechanism #716
    hypothesised is disproven — a frame after the terminal ``result``
    cannot reach the stream, because the CompletedEvent breaks the read
    loop (see ``JsonlStreamState.saw_result``). A ``user`` value on a
    completed run means the result never landed on that stream object, and
    the reason for that is tracked separately.
    """
    if cancelled:
        return False
    if engine != "claude":
        return False
    if saw_result:
        return False
    if last_event_type != "user":
        return False
    if not resume_value:
        return False
    if _is_signal_death(proc_returncode):
        return False
    if proc_returncode not in (0, None):
        return False
    return auto_continued_count < max_retries


def _format_outbox_skipped_notice(skipped: list[tuple[str, str]]) -> str:
    """#524: human-readable notice for outbox entries that were dropped
    rather than delivered. Headline framing matches the agent's intent:
    the user (and the agent reading in next-turn context) should see what
    the agent meant to send and why it didn't ship.

    Sorted by name, capped at 10 entries (rest collapsed to "...").
    """
    lines = ["\U0001f4ce Outbox skipped (unsupported / blocked):"]
    items = sorted(skipped, key=lambda kv: kv[0])
    cap = 10
    for name, reason in items[:cap]:
        suffix = "/" if reason == "directory" else ""
        lines.append(f"- {name}{suffix} — {reason}")
    if len(items) > cap:
        lines.append(f"- … and {len(items) - cap} more")
    return "\n".join(lines)


_OUTBOX_NOTICE_NAME_CAP = 5


def _format_outbox_stale_notice(
    stale: list[tuple[str, float]],
    *,
    archived_to: str | None,
    cleanup: bool,
    outbox_dir: str = ".untether-outbox",
) -> str:
    """#924: one block for outbox entries that predate the run (not sent).

    Newest first, up to 5 names, plus the count and the date range.
    """
    from datetime import datetime

    count = len(stale)
    noun, verb = ("file", "was") if count == 1 else ("files", "were")
    times = [t for _, t in stale]
    first = datetime.fromtimestamp(min(times)).strftime("%Y-%m-%d")
    last = datetime.fromtimestamp(max(times)).strftime("%Y-%m-%d")
    span = first if first == last else f"{first} – {last}"
    lines = [
        f"\U0001f4ce {count} older {noun} {verb} already in {outbox_dir}/ "
        f"before this run ({span}), so they weren't sent:"
    ]
    items = sorted(stale, key=lambda kv: kv[1], reverse=True)
    for name, _ in items[:_OUTBOX_NOTICE_NAME_CAP]:
        lines.append(f"- {name}")
    if count > _OUTBOX_NOTICE_NAME_CAP:
        lines.append(f"- … and {count - _OUTBOX_NOTICE_NAME_CAP} more")
    if archived_to is not None:
        graveyard = archived_to.rstrip("/")
        lines.append(
            f"Moved to {archived_to} — /file get {graveyard} fetches them as a zip."
        )
    elif not cleanup:
        lines.append(
            "Left in place \N{EM DASH} turn on `outbox_cleanup` in"
            " `untether.toml` to move them aside."
        )
    else:
        lines.append("Left in place (moving them aside failed).")
    return "\n".join(lines)


def _format_outbox_overflow_notice(
    overflow: list[str],
    *,
    max_files: int | None,
    archived_to: str | None,
    outbox_dir: str = ".untether-outbox",
) -> str:
    """#924: fresh files beyond ``outbox_max_files`` — previously hidden."""
    count = len(overflow)
    noun, verb = ("file", "wasn't") if count == 1 else ("files", "weren't")
    names = ", ".join(overflow[:_OUTBOX_NOTICE_NAME_CAP])
    if count > _OUTBOX_NOTICE_NAME_CAP:
        names += f" and {count - _OUTBOX_NOTICE_NAME_CAP} more"
    where = (
        f"moved to {archived_to}"
        if archived_to is not None
        else f"left in {outbox_dir}/"
    )
    return (
        f"\U0001f4ce {count} more {noun} {verb} sent "
        f"(the limit is {max_files} per run, `outbox_max_files` in"
        f" `untether.toml`): {names} \N{EM DASH} {where}."
    )


def _format_outbox_failed_notice(
    failed: list[tuple[str, str, bool]], cleanup: bool
) -> str:
    """Files Telegram didn't take: which, and where they are now. ``cleanup``:
    their folder is a run's, which ``prune_old_run_folders`` removes."""
    noun = "file" if len(failed) == 1 else "files"
    lines = [f"\U0001f4ce {len(failed)} {noun} couldn't be sent to Telegram:"]
    lines += [
        f"- {name} \N{EM DASH} still at {where}"
        for name, where, _retry in failed[:_OUTBOX_NOTICE_NAME_CAP]
    ]
    if len(failed) > _OUTBOX_NOTICE_NAME_CAP:
        lines.append(f"- … and {len(failed) - _OUTBOX_NOTICE_NAME_CAP} more")
    again = next((where for _, where, retry in failed if retry), None)
    it = "it" if len(failed) == 1 else "them"
    last = [f"Untether removes {it} after 7 days."] if cleanup else []
    last.append(
        f"To try again, send /file get {again}"
        if again is not None
        else "It's too large for Telegram, so /file get can't send it either."
        if len(failed) == 1
        else "They're too large for Telegram, so /file get can't send them either."
    )
    lines.append(" ".join(last))
    return "\n".join(lines)


def _format_outbox_outside_notice(count: int, run_folder: str) -> str:
    """#1594: files the agent wrote beside, not into, its run folder."""
    noun, verb = ("file", "was") if count == 1 else ("files", "were")
    return (
        f"\U0001f4ce {count} {noun} {verb} written outside this run's folder "
        f"({run_folder}/) and {verb} not sent."
    )


async def _surface_outbox_skipped(
    cfg: ExecBridgeConfig,
    incoming: IncomingMessage,
    user_ref: MessageRef,
    skipped: list[tuple[str, str]],
    outbox_config: Any,
    *,
    result: Any | None = None,
    outside: tuple[int, str] | None = None,
) -> None:
    """#524 rc20 follow-up: send the 📎 Outbox skipped notice as a follow-up
    Telegram message. Extracted so the same surface fires from both the
    normal-completion and pre-auto-continue paths in handle_message, and
    from the run_ok=False branch where outbox delivery itself is skipped
    but the user still needs to know what the agent intended to send.

    The "..." pseudo-entry is the max-files-exceeded notice which we keep
    in logs but skip from the user-facing block (the per-file reason there
    isn't actionable).

    #924: pass the delivery's ``OutboxResult`` as ``result`` to add the
    stale-files block and the overflow block. All three blocks go out as one
    message, all gated by ``outbox_notify_skipped``. A file that couldn't be
    sent (``result.failed``) is always named.

    #1594: ``outside`` = (count, run folder) of files written straight into
    the shared outbox instead of the run's folder; counted, never named.
    """
    blocks: list[str] = []
    if failed := getattr(result, "failed", None):
        # Not gated: a file that got lost on the way isn't one that was skipped.
        blocks.append(
            _format_outbox_failed_notice(
                failed,
                getattr(outbox_config, "outbox_cleanup", True)
                and result.outbox_dir.rsplit("/", 1)[-1].startswith("run-"),
            )
        )
    if not getattr(outbox_config, "outbox_notify_skipped", True):
        skipped, result, outside = [], None, None
    notable = [(name, reason) for (name, reason) in skipped if name != "..."]
    if notable:
        blocks.append(_format_outbox_skipped_notice(notable))
    if result is not None:
        outbox_dir = getattr(result, "outbox_dir", ".untether-outbox")
        if getattr(result, "stale", None):
            blocks.append(
                _format_outbox_stale_notice(
                    result.stale,
                    archived_to=result.stale_archived_to,
                    cleanup=result.cleanup,
                    outbox_dir=outbox_dir,
                )
            )
        if getattr(result, "overflow", None):
            blocks.append(
                _format_outbox_overflow_notice(
                    result.overflow,
                    max_files=result.overflow_limit,
                    archived_to=result.overflow_archived_to,
                    outbox_dir=outbox_dir,
                )
            )
    if outside is not None and outside[0] > 0:
        blocks.append(_format_outbox_outside_notice(*outside))
    if not blocks:
        return
    from .telegram.reply_context import neutralise_controls

    # #1593: outbox names are agent-chosen; no bidi tricks in the notice.
    text = neutralise_controls("\n\n".join(blocks), keep="\n")
    try:
        # What stopped the file may stop this too: kind "final" is kept and sent
        # again once Telegram is back (#1207).
        with message_kind("final" if failed else None):
            await cfg.transport.send(
                channel_id=incoming.channel_id,
                message=RenderedMessage(text=text, extra={}),
                options=SendOptions(
                    reply_to=user_ref,
                    notify=False,
                    thread_id=incoming.thread_id,
                ),
            )
    except Exception:  # noqa: BLE001
        logger.warning("outbox.skipped_notice_failed", exc_info=True)


def _format_auto_continue_notice(auto_continued_count: int) -> str:
    """#551 Tier 1: build the Telegram notice text shown when auto-continue
    fires. The 🔁 prefix distinguishes auto-resume from a fresh start so
    users don't ``/cancel`` the salvage. Appends an attempt suffix once we
    are past the first retry.
    """
    notice = "\U0001f501 Auto-resuming session after upstream Claude Code event"
    if auto_continued_count > 0:
        notice += f" (attempt {auto_continued_count + 1})"
    return notice


def _format_stream_idle_retry_notice(retried_count: int) -> str:
    """#572: notice shown when a Type-A stream-idle timeout auto-retries.
    Mirrors :func:`_format_auto_continue_notice` — the 🔁 prefix signals
    recovery, not failure, so users don't ``/cancel`` the salvage."""
    notice = (
        "\U0001f501 Stream stalled mid-generation (upstream API) — "
        "resuming automatically…"
    )
    if retried_count > 0:
        notice += f" (attempt {retried_count + 1})"
    return notice


def _claude_per_run_cost_usage(
    usage: dict[str, Any] | None,
    *,
    engine: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any] | None:
    """#1322: return a shallow copy of ``usage`` with a session-cumulative
    ``total_cost_usd`` (Claude's) replaced by the read-only per-run delta.
    Read-only because the guard runs before ``_apply_cost_delta`` records."""
    if not engine or usage is None:
        return usage
    if usage_scope(engine, usage).get("cost") != "session_cumulative":
        return usage
    raw_cost = usage.get("total_cost_usd")
    if not isinstance(raw_cost, (int, float)) or isinstance(raw_cost, bool):
        return usage
    from .session_costs import get_session_cost_ledger

    previous = (
        get_session_cost_ledger().last(engine, session_id) if session_id else None
    )
    if previous is None:
        baseline = usage.get("session_cost_baseline")
        if isinstance(baseline, (int, float)) and not isinstance(baseline, bool):
            previous = float(baseline)
    if previous is None:
        return usage
    return {**usage, "total_cost_usd": max(0.0, float(raw_cost) - float(previous))}


def _stream_idle_retry_budget_blocked(
    usage: dict[str, Any] | None,
    *,
    engine: str | None = None,
    session_id: str | None = None,
) -> bool:
    """#572: read-only cost-budget guard for the Type-A auto-retry.

    True when the failed run's cost already trips the per-run cap or the
    daily total has reached the per-day cap — an automatic retry must not
    spend past a limit the user explicitly set. Deliberately read-only:
    ``record_run_cost`` stays with ``_check_cost_budget`` on the delivery
    path so the failed run's cost is not double-counted.
    """
    try:
        from .cost_tracker import CostBudget, check_run_budget
        from .runners.run_options import get_run_options
        from .settings import load_settings_if_exists

        result = load_settings_if_exists()
        if result is None:
            return False
        settings, _ = result
        budget_cfg = settings.cost_budget
        run_options = get_run_options()
        if run_options is not None and run_options.budget_enabled is not None:
            budget_enabled = run_options.budget_enabled
        else:
            budget_enabled = budget_cfg.enabled
        if not budget_enabled:
            return False
        effective_usage = _claude_per_run_cost_usage(
            usage, engine=engine, session_id=session_id
        )
        cost = float((effective_usage or {}).get("total_cost_usd") or 0.0)
        budget = CostBudget(
            max_cost_per_run=budget_cfg.max_cost_per_run,
            max_cost_per_day=budget_cfg.max_cost_per_day,
            warn_at_pct=budget_cfg.warn_at_pct,
            auto_cancel=False,
        )
        alert = check_run_budget(cost, budget)
        return getattr(alert, "level", None) == "exceeded"
    except Exception:  # noqa: BLE001 — match _check_cost_budget's fail-open
        # posture; the retry is bounded to stream_idle_max_retries anyway.
        logger.warning("stream_idle_retry.budget_check_failed", exc_info=True)
        return False


def _should_stream_idle_retry(
    *,
    watchdog: Any,
    stream_idle_class: str | None,
    run_ok: bool,
    cancelled: bool,
    resume_present: bool,
    retried_count: int,
    proc_returncode: int | None,
    usage: dict[str, Any] | None,
    engine: str | None = None,
    session_id: str | None = None,
) -> bool:
    """#572: whether the bounded Type-A stream-idle auto-retry acts on a
    failed result. Type-B (cold-start zero-byte stall) never retries.

    #900: shared by the post-return retry gate and the live-session early
    error delivery, which must hold a result this retry would act on. A
    still-running process has ``proc_returncode=None`` — not a signal death,
    so the early check errs towards holding."""
    if watchdog is None or not getattr(watchdog, "stream_idle_auto_retry", False):
        return False
    if stream_idle_class != "type_a" or run_ok is not False:
        return False
    if cancelled or not resume_present:
        return False
    if retried_count >= getattr(watchdog, "stream_idle_max_retries", 1):
        return False
    if _is_signal_death(proc_returncode):
        return False
    # The guard derives Claude's per-run delta itself; passing engine/session_id
    # through keeps that the single place the baseline is subtracted.
    return not _stream_idle_retry_budget_blocked(
        usage, engine=engine, session_id=session_id
    )


_PREAMBLE_HEAD = (
    "[Untether] You are running via Untether, a Telegram bridge for coding agents. "
    "The user is interacting through Telegram on a mobile device.\n\n"
    "Key constraints:\n"
    "- The user can ONLY see your final assistant text messages\n"
    "- Tool calls, thinking blocks, file contents, and terminal output are invisible\n"
    "- Keep the user informed by writing clear status updates as visible text\n"
    "- If hooks fire at session end, your final response MUST still contain the "
    "user's requested content. Hook concerns are secondary — briefly note them "
    "AFTER the main content, never instead of it.\n\n"
    "Configuration changes (`untether.toml`):\n"
    "- Untether hot-reloads its `untether.toml` (default "
    "`~/.untether/untether.toml`) automatically — "
    "edits take effect within ~1 second of saving.\n"
    "- Do NOT restart the Untether service after editing config "
    "(`systemctl --user restart untether`, an `untether-*` instance unit, or "
    "`launchctl kickstart … untether`). "
    "The restart is unnecessary, and because it shuts down the very session "
    "issuing the command, the graceful drain will time out (120s) and your "
    "final answer to the user will be silently dropped.\n"
    "- Restart-only keys (`bot_token`, `chat_id`, `session_mode`, `topics`, "
    "`message_overflow`, turning on `[triggers] enabled`) are flagged at "
    "reload time — if you didn't see such a warning, no restart is needed.\n\n"
)

# #558 (D23): names a Claude-only tool, so only engines in
# ``PLAN_EXIT_TOOL_ENGINES`` get it.
_CLAUDE_PLAN_MODE_BLOCK = (
    "Plan-mode requirements (when you call `ExitPlanMode`):\n"
    "- Your `plan` parameter MUST be a concise 3–5 bullet summary of your "
    "findings, decisions, or proposed changes — never just a file path. "
    "Keep it short: the plan is shown to the user for approval, not as the "
    "final deliverable.\n"
    "- After `ExitPlanMode` is approved, your next assistant message — "
    "which becomes the user's final Telegram message — should be a brief "
    "CLI-style summary: 3–7 bullets or 1–2 short paragraphs covering key "
    "findings, recommendations, decisions made, and next steps. Aim for "
    "~500–1500 characters total. Do NOT re-paste the full plan content — "
    "the user has already seen it during approval. Brevity is the goal; "
    'do not just write "Plan approved" either.\n\n'
)

# The outbox the preamble names; ``_apply_preamble`` swaps in the run's own
# folder (#1594).
DEFAULT_OUTBOX_DIR = ".untether-outbox"

_PREAMBLE_TAIL = (
    "Every response that completes work MUST end with a structured summary "
    "(keep each section brief — headline bullets, not full content; aim "
    "for ~500–1500 characters total across the whole summary):\n"
    "  ## Summary\n"
    "  ### Completed\n"
    "  - [What was done — short bullets with file paths/line numbers]\n"
    "  - [Key decisions made and why — one line each]\n"
    "  ### Plan/Document Created (if applicable)\n"
    "  - [Path AND a 3–5 bullet headline summary — the user has already "
    "seen the plan during approval, so this is a pointer + headline, not "
    "a re-paste of the full content]\n"
    "  ### Files for Review (if applicable)\n"
    "  - To send files to the user, write them to `.untether-outbox/`\n"
    "  - Example: `mkdir -p .untether-outbox && cp docs/plan.md .untether-outbox/`\n"
    "  - Files are delivered as Telegram documents when the run completes\n"
    "  - Only files written or copied into it during this run are sent. "
    "To resend an older file, copy it in again.\n"
    "  - The user can also request any project file with `/file get <path>`\n"
    "  ### Next Steps\n"
    "  - [Remaining work, if any]\n"
    "  ### Decisions Needed (if any)\n"
    "  - [Blocking questions — state your recommended option clearly]"
)

# The full text (Claude's). ``[preamble] text`` overrides are compared
# against it, and it is what every engine got before #558.
_DEFAULT_PREAMBLE = _PREAMBLE_HEAD + _CLAUDE_PLAN_MODE_BLOCK + _PREAMBLE_TAIL

_ASK_QUESTIONS_OFF_TEXT = (
    "\n\nDo NOT call AskUserQuestion. Proceed with reasonable defaults. "
    "State any assumptions in your Decisions Needed summary section."
)
_ASK_QUESTIONS_ON_TEXT = (
    "\n\nWhen you need clarification from the user, use AskUserQuestion "
    "with clear options. The user will see interactive buttons to choose from."
)
# #980: agy's own tool is ``ask_question``; its buttons need Untether's agy
# plugin, and a question nobody can answer is skipped (the turn goes on).
_AGY_ASK_OFF_TEXT = (
    "\n\nDo NOT call ask_question. Proceed with reasonable defaults. "
    "State any assumptions in your Decisions Needed summary section."
)
_AGY_ASK_ON_TEXT = (
    "\n\nWhen you need clarification from the user, use the ask_question tool "
    "with clear options. The user will see buttons in Telegram to choose from; "
    "if no answer comes back, carry on with sensible defaults and say what "
    "you assumed."
)
# Engines with no question buttons (everything but Claude, and Antigravity
# without Untether's agy plugin).
_REPLY_CLARIFICATION_TEXT = (
    "\n\nIf you need clarification, say so in your final reply — the user "
    "will answer in their next message."
)


def _default_preamble(engine: str) -> str:
    from .telegram.engine_overrides import PLAN_EXIT_TOOL_ENGINES

    if engine in PLAN_EXIT_TOOL_ENGINES:
        return _DEFAULT_PREAMBLE
    return _PREAMBLE_HEAD + _PREAMBLE_TAIL


def _load_preamble_settings():
    """Load preamble settings from config, returning defaults if unavailable."""
    try:
        from .settings import PreambleSettings, load_settings_if_exists

        result = load_settings_if_exists()
        if result is None:
            return PreambleSettings()
        settings, _ = result
        return settings.preamble
    except Exception:  # noqa: BLE001
        logger.warning("preamble_settings.load_failed", exc_info=True)
        from .settings import PreambleSettings

        return PreambleSettings()


def _join_outbox(outbox_dir: str, subdir: str) -> str:
    """#1594: ``<outbox_dir>/<run folder>`` (or the outbox itself)."""
    return f"{outbox_dir.rstrip('/')}/{subdir}" if subdir else outbox_dir


def _apply_preamble_named(
    prompt: str,
    engine: str,
    *,
    transport: str | None = None,
    outbox_dir: str | None = None,
    outbox_base: str = DEFAULT_OUTBOX_DIR,
) -> tuple[str, bool]:
    """Prepend the context preamble to the prompt if enabled.

    Capability-driven (#558, D23): only engines with question buttons are
    told to call ``AskUserQuestion`` and only engines with ``ExitPlanMode``
    get the plan-mode block. Claude's text is byte-identical to before; a
    ``[preamble] text`` override is used verbatim for every engine, except
    that the outbox it names becomes this run's own folder (``outbox_dir``,
    #1594): ``.untether-outbox`` in the default text, the configured
    ``outbox_base`` in a custom one. Returns ``(prompt, named)``: ``named``
    says whether the preamble itself named ``outbox_dir`` (never inferred
    from the prompt, which holds user text).
    """
    if engine == "antigravity" or (engine == "codex" and transport == "app-server"):
        from .utils.antigravity_argv import COMPACT_COMMAND, native_compact_prompt

        native = native_compact_prompt(prompt)
        # #964: Codex takes only a bare /compact (D6); with text it's a prompt.
        if native is not None and (
            engine == "antigravity" or native == COMPACT_COMMAND
        ):
            # #1114: agy's own /compact must reach it as the command itself;
            # the preamble in front would make it text for the model.
            logger.info("preamble.skipped", reason="native_command")
            return prompt, False
    if engine == "codex" and transport == "app-server":
        from .runners.run_options import CODEX_PLAN_MODES, get_run_options

        run_opts = get_run_options()
        if run_opts is not None and run_opts.permission_mode in CODEX_PLAN_MODES:
            # #965: Codex's own plan template governs a plan turn's output;
            # the preamble's summary format fights its <proposed_plan>.
            logger.info("preamble.skipped", reason="codex_plan_mode")
            return prompt, False
    cfg = _load_preamble_settings()
    if not cfg.enabled:
        logger.debug("preamble.disabled")
        return prompt, False
    text = cfg.text if cfg.text is not None else _default_preamble(engine)
    if not text:
        logger.debug("preamble.disabled")
        return prompt, False
    named = False
    if outbox_dir:
        source = DEFAULT_OUTBOX_DIR if cfg.text is None else outbox_base
        # Whole path tokens only: ``out`` must not rewrite ``outline``.
        token = rf"(?<![\w.-]){re.escape(source.rstrip('/'))}(?![\w.-])"
        text, substitutions = re.subn(token, lambda _m: outbox_dir, text)
        named = substitutions > 0

    from .runners.run_options import get_run_options
    from .telegram.engine_overrides import ask_questions_supported
    from .utils.paths import get_run_base_dir

    if ask_questions_supported(engine, get_run_base_dir()):
        # AskUserQuestion guidance based on the per-chat toggle.
        run_opts = get_run_options()
        # Default is ON (ask_questions=None treated as True)
        ask_questions = run_opts.ask_questions if run_opts else None
        agy = engine == "antigravity"
        if ask_questions is False:
            text += _AGY_ASK_OFF_TEXT if agy else _ASK_QUESTIONS_OFF_TEXT
        else:
            text += _AGY_ASK_ON_TEXT if agy else _ASK_QUESTIONS_ON_TEXT
    else:
        text += _REPLY_CLARIFICATION_TEXT

    source = "default"
    if cfg.text is not None:
        source = "config"
    if cfg.text is not None and cfg.text != _DEFAULT_PREAMBLE:
        source = "override"
    logger.info("preamble.applied", preamble_len=len(text), source=source)
    return f"{text}\n\n---\n\n{prompt}", named


def _apply_preamble(
    prompt: str,
    engine: str,
    *,
    transport: str | None = None,
    outbox_dir: str | None = None,
    outbox_base: str = DEFAULT_OUTBOX_DIR,
) -> str:
    """:func:`_apply_preamble_named` without the flag."""
    return _apply_preamble_named(
        prompt,
        engine,
        transport=transport,
        outbox_dir=outbox_dir,
        outbox_base=outbox_base,
    )[0]


def _resolve_presenter(
    default_presenter: Presenter, channel_id: ChannelId
) -> Presenter:
    """Return a presenter with the effective verbosity for this channel.

    Checks for a per-chat /verbose override. If one exists and differs from
    the default presenter's formatter, creates a new presenter with the
    overridden verbosity. Otherwise returns the default.
    """
    try:
        from .markdown import MarkdownFormatter
        from .telegram.bridge import TelegramPresenter
        from .telegram.commands.verbose import get_verbosity_override

        override = get_verbosity_override(channel_id)
        if override is None:
            return default_presenter
        # Only create a new presenter if the override differs
        if (
            isinstance(default_presenter, TelegramPresenter)
            and default_presenter._formatter.verbosity == override
        ):
            return default_presenter
        if isinstance(default_presenter, TelegramPresenter):
            formatter = MarkdownFormatter(
                max_actions=default_presenter._formatter.max_actions,
                command_width=default_presenter._formatter.command_width,
                verbosity=override,
                show_context_usage=default_presenter._formatter.show_context_usage,
            )
            return TelegramPresenter(
                formatter=formatter,
                message_overflow=default_presenter._message_overflow,
            )
    except Exception:  # noqa: BLE001
        logger.debug("resolve_presenter.failed", exc_info=True)
    return default_presenter


def _refresh_progress_settings(
    presenter: Presenter, override: Presenter | None = None
) -> Any:
    """Push the current ``[progress]`` settings into ``presenter`` (#269).

    ``override`` is the per-chat ``/verbose`` presenter of the turn before: it
    takes the refreshed values too, except the verbosity it overrides.
    Returns the settings snapshot.
    """
    from .telegram.bridge import TelegramPresenter

    progress_cfg = _load_progress_settings()
    refresh = getattr(presenter, "refresh_progress_settings", None)
    if callable(refresh):
        try:
            refresh(progress_cfg)
        except Exception:  # noqa: BLE001
            logger.debug("progress_settings.refresh_failed", exc_info=True)
    if (
        override is not None
        and override is not presenter
        and isinstance(override, TelegramPresenter)
        and isinstance(presenter, TelegramPresenter)
    ):
        override._formatter.max_actions = presenter._formatter.max_actions
        override._formatter.show_context_usage = presenter._formatter.show_context_usage
    return progress_cfg


# #410: schema-mismatch surfacing — promoted from one-shot per-process to
# per-call counter so the issue-watcher actually creates an issue when API-
# shape drift starts happening (one-shot logs only fire once per restart, so
# operators were missing ongoing drift between restarts). Counter is exposed
# for the /usage debug section.
_USAGE_SCHEMA_MISMATCH_COUNT = 0
# #410: legacy boolean kept temporarily for any external code that imported
# `_USAGE_SCHEMA_WARNED`. It now mirrors "count > 0" rather than gating
# subsequent warnings — the new counter logs every call.
_USAGE_SCHEMA_WARNED = False
_USAGE_EXPECTED_WINDOW_FIELDS = frozenset({"utilization", "resets_at"})


def get_usage_schema_mismatch_count() -> int:
    """Return the running count of subscription-usage schema mismatches (#410).

    Used by the ``/usage`` debug section. Tests reset by setting
    ``_USAGE_SCHEMA_MISMATCH_COUNT = 0`` directly on the module.
    """
    return _USAGE_SCHEMA_MISMATCH_COUNT


def _validate_usage_schema(data: dict[str, Any]) -> None:
    """Log a warning every time the subscription-usage payload is missing
    expected fields. Does not mutate `data` — downstream code already handles
    missing sections defensively; this is purely an observability signal so
    API-shape drift is noticed instead of silently ignored.

    #410: changed from one-shot-per-process to per-call so the
    issue-watcher fires for ongoing drift. The structlog event includes a
    cumulative ``count`` field so callers can rate-limit on their side if
    they want.
    """
    global _USAGE_SCHEMA_MISMATCH_COUNT, _USAGE_SCHEMA_WARNED
    missing: list[str] = []
    for window in ("five_hour", "seven_day"):
        section = data.get(window)
        if section is None:
            continue
        if not isinstance(section, dict):
            missing.append(f"{window}:not_a_dict")
            continue
        missing.extend(
            f"{window}.{field_name}"
            for field_name in _USAGE_EXPECTED_WINDOW_FIELDS
            if field_name not in section
        )
    if missing:
        _USAGE_SCHEMA_MISMATCH_COUNT += 1
        _USAGE_SCHEMA_WARNED = True
        logger.warning(
            "claude_usage.schema_mismatch",
            missing=missing,
            count=_USAGE_SCHEMA_MISMATCH_COUNT,
        )


def _rate_limit_warning_line(engine_state: Any) -> str | None:
    """#1150: the near-limit warning for a Claude final, built from Claude
    Code's own ``rate_limit_event`` snapshot (``unifiedWindows``, stashed on
    ``ClaudeStreamState.rate_limit_windows`` by the runner). Reads no login
    token and makes no HTTP call.

    ``None`` when there is nothing to warn about: no snapshot this run (the
    CLI sends one only when a rounded utilization or reset moves, and never
    for API-key / Bedrock / Vertex logins), the 5-hour window is under 70 %,
    or its ``resetsAt`` has already passed (the snapshot no longer applies).
    """
    windows = getattr(engine_state, "rate_limit_windows", None)
    if not isinstance(windows, dict):
        return None
    five_hour = windows.get("five_hour")
    if not isinstance(five_hour, dict):
        return None
    utilization = five_hour.get("utilization")
    if not isinstance(utilization, (int, float)):
        return None
    now = time.time()
    resets_at = five_hour.get("resets_at")
    if not isinstance(resets_at, (int, float)):
        resets_at = None
    elif resets_at <= now:
        return None
    pct_5h = utilization * 100
    if pct_5h < _USAGE_WARN_PCT:
        return None

    from datetime import UTC, datetime

    from .telegram.commands.usage import _time_until

    reset = (
        _time_until(datetime.fromtimestamp(resets_at, UTC).isoformat())
        if resets_at is not None
        else None
    )
    seven_day = windows.get("seven_day")
    pct_7d = 0.0
    if isinstance(seven_day, dict):
        util_7d = seven_day.get("utilization")
        reset_7d = seven_day.get("resets_at")
        if isinstance(util_7d, (int, float)) and not (
            isinstance(reset_7d, (int, float)) and reset_7d <= now
        ):
            pct_7d = util_7d * 100
    seven_part = f" | 7d: {pct_7d:.0f}%" if pct_7d else ""
    reset_part = f" ({reset})" if reset else ""

    if pct_5h >= 100:
        return (
            f"\n\U0001f6d1 5h limit hit \u2014 resets in {reset}"
            if reset
            else "\n\U0001f6d1 5h limit hit"
        )
    if pct_5h >= _USAGE_CRITICAL_PCT:
        return f"\n\u26a0\ufe0f 5h: {pct_5h:.0f}%{reset_part}{seven_part}"
    return f"\n\u26a15h: {pct_5h:.0f}%{reset_part}{seven_part}"


async def _maybe_append_usage_footer(
    msg: RenderedMessage,
    *,
    always_show: bool = False,
    engine_state: Any = None,
) -> RenderedMessage:
    """Claude's subscription-usage footer.

    *always_show* (the opt-in ``[footer] show_subscription_usage``, or the
    chat's override) fetches usage from Anthropic with the local Claude Code
    login and appends a compact line. Otherwise (the default) only a
    near-limit warning is added, taken from the run's ``rate_limit_event``
    snapshot in *engine_state*: no token read, no HTTP call (#1150).
    """
    if not always_show:
        try:
            line = _rate_limit_warning_line(engine_state)
        except Exception:  # noqa: BLE001 — cosmetic footer must never block final message
            logger.debug("usage_footer.failed", exc_info=True)
            return msg
        return _insert_footer_line(msg, line) if line else msg
    try:
        from .telegram.commands.usage import format_usage_compact
        from .utils.usage_cache import fetch_claude_usage_cached

        data = await fetch_claude_usage_cached()
        _validate_usage_schema(data)
        compact = format_usage_compact(data)
        if compact:
            return _insert_footer_line(msg, f"\n\u26a1 {compact}")
        return msg
    except Exception:  # noqa: BLE001 — cosmetic footer must never block final message
        logger.debug("usage_footer.failed", exc_info=True)
        return msg


async def _maybe_append_antigravity_quota_footer(
    msg: RenderedMessage,
    *,
    always_show: bool = False,
    runner: Any = None,
) -> RenderedMessage:
    """Antigravity's quota footer (#979): built from what ``/usage`` last
    cached for this agy, if that is under 15 min old. It never starts agy —
    a final must not wait on a quota probe (REVIEW M8) — so with nothing
    cached the message is returned unchanged.

    Same rule as Claude's: *always_show* adds a compact line per quota
    group, otherwise only groups at 70 % or more of a limit are shown."""
    try:
        from .utils import antigravity_quota

        command = getattr(runner, "command", None)
        cmd = command() if callable(command) else None
        snapshot = antigravity_quota.peek_quota(
            cmd if isinstance(cmd, str) else None,
            max_age_s=antigravity_quota.FOOTER_MAX_AGE_S,
        )
        if snapshot is None:
            return msg
        for line in antigravity_quota.format_quota_footer(
            snapshot, always_show=always_show
        ):
            msg = _insert_footer_line(msg, f"\n{line}")
        return msg
    except Exception:  # noqa: BLE001 — cosmetic footer must never block final message
        logger.debug("usage_footer.failed", exc_info=True)
        return msg


async def _maybe_append_codex_quota_footer(
    msg: RenderedMessage,
    *,
    always_show: bool = False,
    runner: Any = None,
) -> RenderedMessage:
    """Codex's quota footer (#966), both transports: peeks what ``/usage``,
    an app-server ``account/rateLimits/updated`` push or the DEC-27 warm-up
    cached (≤ 15 min). Never spawns: exec has no rate-limit event and no
    process after the run (Codex register gap row)."""
    try:
        from .runners import codex_reads

        command = getattr(runner, "command", None)
        cmd = command() if callable(command) else None
        usage = codex_reads.peek_usage(cmd if isinstance(cmd, str) else "codex")
        if usage is None:
            return msg
        for line in codex_reads.format_usage_footer(usage, always_show=always_show):
            msg = _insert_footer_line(msg, f"\n{line}")
        return msg
    except Exception:  # noqa: BLE001 — cosmetic footer must never block final message
        logger.debug("usage_footer.failed", exc_info=True)
        return msg


# #979: engine → its subscription-usage footer. The keys are
# ``SUBSCRIPTION_USAGE_SUPPORTED_ENGINES`` (which also shows the /config
# toggle). Each entry looks its function up when called. ``engine_state`` is
# the run's stream engine state: Claude's warning reads its
# ``rate_limit_event`` snapshot (#1150); Antigravity ignores it.
SUBSCRIPTION_FOOTERS: dict[str, Callable[..., Awaitable[RenderedMessage]]] = {
    "claude": lambda msg, *, always_show, runner, engine_state=None: (
        _maybe_append_usage_footer(
            msg, always_show=always_show, engine_state=engine_state
        )
    ),
    "antigravity": lambda msg, *, always_show, runner, engine_state=None: (
        _maybe_append_antigravity_quota_footer(
            msg, always_show=always_show, runner=runner
        )
    ),
    "codex": lambda msg, *, always_show, runner, engine_state=None: (
        _maybe_append_codex_quota_footer(msg, always_show=always_show, runner=runner)
    ),
}


async def _append_subscription_footer(
    runner: Any,
    msg: RenderedMessage,
    footer_cfg: Any = None,
    *,
    engine_state: Any = None,
) -> RenderedMessage:
    """Append the engine's subscription-usage footer, if it has one.

    ``[footer] show_subscription_usage`` (then the chat's override) picks
    the always-on compact line; without it only the warnings show — for
    Claude from the run's own ``rate_limit_event`` data, with no login-token
    read or usage call (#1150)."""
    footer = SUBSCRIPTION_FOOTERS.get(runner.engine)
    if footer is None:
        return msg
    if footer_cfg is None:
        footer_cfg = _load_footer_settings()
    from .runners.run_options import get_run_options

    run_opts = get_run_options()
    show_sub = footer_cfg.show_subscription_usage
    if run_opts and run_opts.show_subscription_usage is not None:
        show_sub = run_opts.show_subscription_usage
    return await footer(
        msg, always_show=show_sub, runner=runner, engine_state=engine_state
    )


def _apply_cost_delta(
    engine: str,
    session_id: str | None,
    usage: dict[str, Any] | None,
    *,
    resumed: bool,
) -> dict[str, Any] | None:
    """Return ``usage`` with ``total_cost_usd`` replaced by the spend since
    the previous result of the same session (#778).

    Only for an engine whose runner declares ``cost="session_cumulative"``
    (#850; Claude, probe F12). Other engines' values are per-run and pass
    through. The cumulative value is kept as ``session_total_cost_usd``.
    """
    if not usage or not session_id:
        return usage
    if usage_scope(engine, usage).get("cost") != "session_cumulative":
        return usage
    raw = usage.get("total_cost_usd")
    if not isinstance(raw, (int, float)):
        return usage
    from .session_costs import get_session_cost_ledger

    baseline = usage.get("session_cost_baseline")
    try:
        result = get_session_cost_ledger().record(
            engine,
            session_id,
            float(raw),
            resumed=resumed,
            baseline=float(baseline) if isinstance(baseline, (int, float)) else None,
        )
    except Exception:  # noqa: BLE001 — accounting must never break delivery
        logger.warning("cost.delta_failed", exc_info=True)
        return usage
    logger.info(
        "cost.turn_delta",
        engine=engine,
        session_id=session_id,
        delta_usd=round(result.delta, 6),
        cumulative_usd=round(result.cumulative, 6),
        source=result.source,
        **_background_log_fields(engine, usage),
    )
    return {
        **usage,
        "total_cost_usd": result.delta,
        "session_total_cost_usd": result.cumulative,
    }


def _engine_note(stream: Any, name: str) -> str | None:
    """#1061: a short line an engine's state offers for the progress message
    (duck-typed like ``awaiting_background``); None when it has none."""
    probe = getattr(getattr(stream, "engine_state", None), name, None)
    if not callable(probe):
        return None
    try:
        note = probe()
    except Exception:  # noqa: BLE001 — cosmetic; never break a render
        logger.debug("progress_edits.engine_note_failed", note=name, exc_info=True)
        return None
    return note if isinstance(note, str) and note else None


def _note_new_session(engine: str, session_id: str) -> None:
    """#1370: see ``SessionCostLedger.note_new_session``."""
    from .session_costs import get_session_cost_ledger

    try:
        get_session_cost_ledger().note_new_session(engine, session_id)
    except Exception:  # noqa: BLE001 — accounting must never break a run
        logger.warning("usage.note_new_session_failed", exc_info=True)


def _apply_token_delta(
    engine: str,
    session_id: str | None,
    usage: dict[str, Any] | None,
    *,
    resumed: bool,
) -> dict[str, Any] | None:
    """Return ``usage`` with its token fields rewritten to this run's share
    (#419). Passthrough (the same object, no ``token_delta_source``) when the
    runner declares no ``tokens`` usage scope (#850), there is no session id,
    or the usage carries no token counts."""
    if not usage or not session_id:
        return usage
    scope = usage_scope(engine, usage).get("tokens")
    if scope is None:
        return usage
    counts = token_counts(usage)
    if counts is None:
        return usage
    from .session_costs import get_session_cost_ledger

    run_tokens = usage.get(RUN_TOKENS_KEY)
    try:
        result = get_session_cost_ledger().record_tokens(
            engine,
            session_id,
            counts,
            scope=scope,
            resumed=resumed,
            run_tokens=run_tokens if isinstance(run_tokens, Mapping) else None,
        )
    except Exception:  # noqa: BLE001 — accounting must never break delivery
        logger.warning("usage.token_delta_failed", exc_info=True)
        return usage
    logger.info(
        "usage.token_delta",
        engine=engine,
        session_id=session_id,
        source=result.source,
        input_delta=result.delta.get("input_tokens", 0),
        output_delta=result.delta.get("output_tokens", 0),
        reasoning_delta=result.delta.get("reasoning_output_tokens", 0),
        cumulative_input=result.cumulative.get("input_tokens", 0),
        cumulative_output=result.cumulative.get("output_tokens", 0),
        runs=result.runs,
    )
    if scope == "per_run":
        # The per-run figures are already this run's; add the session total.
        return {**usage, "session_total_usage": result.cumulative}
    # The flat fields now mean *this run*, like total_cost_usd after #778.
    return {
        **usage,
        **result.delta,
        "thread_total_usage": result.cumulative,
        "token_delta_source": result.source,
    }


def _record_cancelled_tokens(
    engine: str, resume: ResumeToken | None, stream: Any, *, resumed: bool
) -> None:
    """#1792: a cancelled turn has no completed event, so its share of a
    running thread total would be counted as the next run's. The engine state
    offers that total (duck-typed; Codex app-server only)."""
    probe = getattr(getattr(stream, "engine_state", None), "unreported_usage", None)
    if resume is not None and callable(probe):
        _apply_token_delta(engine, resume.value, probe(), resumed=resumed)


def _format_run_cost(
    usage: dict[str, Any] | None, *, thread_cumulative: bool = False
) -> str | None:
    """Format run cost/usage from CompletedEvent into a footer line.

    Token counts come from either usage shape via ``token_counts()``
    (#417): nested ``usage["usage"]`` (Claude, OpenCode) or flat (Codex).
    ``thread_cumulative`` marks an engine whose raw usage is a running thread
    total (#419): when the ledger did not turn it into a per-run delta
    (``token_delta_source`` missing, or ``baseline_unknown``) the figure is
    labelled `` · thread total``.
    """
    if not usage:
        return None
    cost = usage.get("total_cost_usd")
    counts = token_counts(usage)
    if cost is None and counts is None:
        return None
    parts: list[str] = []
    if cost is not None:
        cost_part = f"${cost:.2f}" if cost >= 0.01 else f"${cost:.4f}"
        if agents := _background_agents(usage):
            # #821: the figure includes background agents' spend.
            cost_part += f" · incl. {_plural(agents, 'bg agent')}"
        parts.append(cost_part)
    turns = usage.get("num_turns")
    if turns is not None:
        parts.append(f"{turns} tn")
    duration_ms = usage.get("duration_ms")
    if duration_ms:
        secs = duration_ms / 1000
        if secs >= 60:
            mins = int(secs // 60)
            remaining = int(secs % 60)
            parts.append(f"{mins}m {remaining}s")
        else:
            parts.append(f"{secs:.1f}s")
    if counts is not None:
        input_tokens = counts.get("input_tokens", 0)
        output_tokens = counts.get("output_tokens", 0)

        def _fmt_tokens(n: int) -> str:
            if n >= 1_000_000:
                return f"{n / 1_000_000:.1f}M"
            if n >= 1_000:
                return f"{n / 1_000:.1f}k"
            return str(n)

        token_part = f"{_fmt_tokens(input_tokens)}/{_fmt_tokens(output_tokens)}"
        if thread_cumulative and usage.get("token_delta_source") in (
            None,
            "baseline_unknown",
            "unreported_runs",
        ):
            token_part += " · thread total"
        parts.append(token_part)
    return " · ".join(parts) or None


# #658: one-shot per process — see _warn_cost_visibility_gap.
_cost_visibility_gap_warned = False
_cost_visibility_gap_lock = threading.Lock()


def _warn_cost_visibility_gap(cost: float, settings: Any, budget_enabled: bool) -> None:
    """#658: emit ONE ``config.cost_visibility_gap`` WARNING per process when
    real API spend is neither displayed (``[footer] show_api_cost=false``)
    nor bounded (no effective ``[cost_budget]``) — without it the operator
    has no in-product moment to learn the burn rate. Pure config-shape
    inspection; no billing inference. The fleet's issue watcher ingests
    WARNING-level events, so log-only still reaches the operator.
    """
    global _cost_visibility_gap_warned
    budget_cfg = settings.cost_budget
    no_effective_budget = not budget_enabled or (
        budget_cfg.max_cost_per_run is None and budget_cfg.max_cost_per_day is None
    )
    footer = settings.footer
    if not no_effective_budget or footer.show_api_cost:
        return
    with _cost_visibility_gap_lock:
        if _cost_visibility_gap_warned:
            return
        _cost_visibility_gap_warned = True
    logger.warning(
        "config.cost_visibility_gap",
        total_cost_usd=cost,
        cost_budget_enabled=budget_enabled,
        has_per_run_budget=budget_cfg.max_cost_per_run is not None,
        has_per_day_budget=budget_cfg.max_cost_per_day is not None,
        show_api_cost=footer.show_api_cost,
        show_subscription_usage=footer.show_subscription_usage,
    )


def _background_agents(usage: dict[str, Any] | None) -> int:
    """#821: background agents active since the previous result, as the
    Claude runner reports on ``usage["background"]`` (0 when absent)."""
    background = (usage or {}).get("background")
    if not isinstance(background, dict):
        return 0
    agents = background.get("agents")
    if isinstance(agents, int) and not isinstance(agents, bool) and agents > 0:
        return agents
    return 0


def _background_log_fields(
    engine: str | None, usage: dict[str, Any] | None
) -> dict[str, Any]:
    """#821: the ``cost.turn_delta`` / ``cost.run_outlier`` fields naming the
    background agents whose spend a Claude cost delta includes. Claude's
    ``total_cost_usd`` counts subagent requests with no per-agent split, so
    this labels the figure rather than dividing it. ``engine=None``: decide
    from the presence of ``usage["background"]``. Other engines: none."""
    background = (usage or {}).get("background")
    if engine is None:
        if not isinstance(background, dict):
            return {}
    elif engine != "claude":
        return {}
    fields: dict[str, Any] = {"bg_agents": _background_agents(usage)}
    if isinstance(background, dict):
        for key, field_name in (
            ("agents_live", "bg_agents_live"),
            ("agents_ended", "bg_agents_ended"),
            ("task_ids", "bg_task_ids"),
        ):
            if key in background:
                fields[field_name] = background[key]
    return fields


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _run_shape_fields(usage: dict[str, Any], cost: float) -> dict[str, Any]:
    """#717: the ``cost.run_outlier`` fields that explain a spend figure.

    ``num_turns`` is the single highest-value discriminator; ``duration_api_ms``
    separates "slow and expensive" from "fast and expensive"; the cache-read /
    input token pair makes the context-bloat case self-evident (a high
    cache-read-to-input ratio is the 2-turn/$20 signature). ``usd_per_turn``
    is derived, but it is the number an operator reads first.

    Every field is best-effort: engines other than Claude may populate a
    different subset, so anything absent is simply omitted rather than logged
    as ``None``. Never raises — the caller is on the delivery path.
    """
    fields: dict[str, Any] = {}
    num_turns = usage.get("num_turns")
    if isinstance(num_turns, int):
        fields["num_turns"] = num_turns
        if num_turns > 0:
            fields["usd_per_turn"] = round(cost / num_turns, 4)
    for key in ("duration_ms", "duration_api_ms"):
        value = usage.get(key)
        if isinstance(value, int):
            fields[key] = value
    tokens = usage.get("usage")
    if isinstance(tokens, dict):
        for key in (
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        ):
            value = tokens.get(key)
            if isinstance(value, int):
                fields[key] = value
    return fields


def _check_run_cost_outlier(usage: dict[str, Any] | None) -> str | None:
    """#702: emit ``cost.run_outlier`` for any single run above the threshold,
    **regardless of whether a ``[cost_budget]`` is configured**, and return the
    one-line chat notice (or ``None``).

    #658's ``config.cost_visibility_gap`` is a once-per-process config-shape
    diagnostic and works as designed — but it means a session can spend
    unboundedly after that single line. ``check_run_budget`` returns early
    without a configured budget, so ``warn_at_pct`` never evaluates and no
    alert can fire at any spend level. This is the signal that survives an
    empty ``[cost_budget]``.

    Fail-open like :func:`_check_cost_budget`: a config read that blows up must
    never take down the delivery path.
    """
    if not usage:
        return None
    cost = usage.get("total_cost_usd")
    if cost is None or cost <= 0:
        return None
    try:
        from .cost_tracker import DEFAULT_RUN_OUTLIER_USD
        from .settings import load_settings_if_exists

        result = load_settings_if_exists()
        if result is None:
            return None
        settings, _ = result
        budget_cfg = settings.cost_budget
        threshold = budget_cfg.warn_run_above_usd
        if threshold is None:
            threshold = DEFAULT_RUN_OUTLIER_USD
        if threshold <= 0 or cost < threshold:
            return None
        footer = settings.footer
        logger.warning(
            "cost.run_outlier",
            total_cost_usd=cost,
            threshold_usd=threshold,
            budget_configured=budget_cfg.enabled,
            show_api_cost=footer.show_api_cost,
            show_subscription_usage=footer.show_subscription_usage,
            # #717: the shape of the spend, not just its size. Without these
            # a 2-turn $20.50 run and a 40-turn $19.58 run are identical in
            # the log, and they call for opposite operator responses — the
            # first says "this session's context has grown expensive, start
            # a fresh one", the second says "big task, nothing to do".
            # All of it already sits in the `usage` dict this function
            # receives (`_usage_payload` in runners/claude.py); it was
            # simply not forwarded.
            **_run_shape_fields(usage, cost),
            # #821: background agents whose spend this figure includes.
            **_background_log_fields(None, usage),
        )
        if not budget_cfg.notify_run_outlier:
            return None
        notice = (
            f"\U0001f4b8 This run cost ${cost:.2f} (over the ${threshold:.2f} alert)"
        )
        if agents := _background_agents(usage):
            notice += (
                f" \N{EM DASH} includes spend by "
                f"{_plural(agents, 'background agent')} since the previous reply"
            )
        return notice
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "cost.run_outlier_check_failed",
            error=str(exc),
            error_type=exc.__class__.__name__,
        )
        return None


def _check_cost_budget(
    usage: dict[str, Any] | None,
    *,
    run_cost: float | None = None,
) -> tuple[str | None, object | None]:
    """Check run cost against budget.

    Returns ``(alert_text, alert_object)`` where *alert_object* is a
    :class:`CostAlert` (or *None*) containing ``ratio`` and ``level`` fields
    for inline budget suffix rendering.

    ``usage`` is this result's cost (added to the daily total). ``run_cost``
    (#1323) is the run's total so far, every turn of a live session, which
    the per-run alert compares, the same total "Stop at limit" uses.

    Per-chat overrides for ``budget_enabled`` and ``budget_auto_cancel``
    are read from :func:`get_run_options` when available.
    """
    if not usage:
        return None, None
    cost = usage.get("total_cost_usd")
    if cost is None or cost <= 0:
        return None, None
    try:
        from .cost_tracker import (
            CostBudget,
            check_run_budget,
            format_cost_alert,
            record_run_cost,
        )
        from .runners.run_options import get_run_options
        from .settings import load_settings_if_exists

        record_run_cost(cost)

        result = load_settings_if_exists()
        if result is None:
            return None, None
        settings, _ = result
        budget_cfg = settings.cost_budget

        # Per-chat overrides take priority over global config
        run_options = get_run_options()
        if run_options is not None and run_options.budget_enabled is not None:
            budget_enabled = run_options.budget_enabled
        else:
            budget_enabled = budget_cfg.enabled
        _warn_cost_visibility_gap(cost, settings, budget_enabled)
        if not budget_enabled:
            return None, None

        if run_options is not None and run_options.budget_auto_cancel is not None:
            auto_cancel = run_options.budget_auto_cancel
        else:
            auto_cancel = budget_cfg.auto_cancel

        budget = CostBudget(
            max_cost_per_run=budget_cfg.max_cost_per_run,
            max_cost_per_day=budget_cfg.max_cost_per_day,
            warn_at_pct=budget_cfg.warn_at_pct,
            auto_cancel=auto_cancel,
        )
        alert = check_run_budget(cost if run_cost is None else run_cost, budget)
        if alert is not None:
            return format_cost_alert(alert), alert
        return None, None
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "cost_budget.check_failed",
            error=str(exc),
            error_type=exc.__class__.__name__,
        )
        return None, None


@dataclass(frozen=True, slots=True)
class _CompletionAccounting:
    """What ``_account_completion`` settled for one result (#806): the
    per-run / per-turn usage (#778 delta applied) plus the budget and
    outlier notices the final message may render."""

    resume_value: str | None
    run_usage: dict[str, Any] | None
    cost_alert_text: str | None
    cost_alert: object | None
    outlier_text: str | None
    # #896: "Stop at limit" footer line when this result ends the session.
    budget_stop_text: str | None = None
    # #1220: the run's journal line, when the caller writes it itself (a
    # quiet-end candidate, decided only after the accounting).
    journal_fields: dict[str, Any] | None = None


def _add_budget_run_cost(
    state: dict[str, Any], run_usage: dict[str, Any] | None
) -> float:
    """#896: add a result's spend (the #778 per-run / per-turn delta) to the
    run's cumulative cost, the whole live run's spend; returns the total."""
    cost = (run_usage or {}).get("total_cost_usd")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost > 0:
        state["run_cost"] += float(cost)
    # #1125: the run's model turns too, for a trigger's run-wide max_turns.
    turns = (run_usage or {}).get("num_turns")
    if isinstance(turns, int) and not isinstance(turns, bool) and turns > 0:
        state["run_turns"] = state.get("run_turns", 0) + turns
    return state["run_cost"]


def _note_budget_run_cost(
    state: dict[str, Any],
    *,
    engine: str,
    session_id: str | None,
) -> str | None:
    """#896: decide whether a live session must end after this reply, from
    the run's cumulative cost (``_add_budget_run_cost`` has added this
    result already).

    Returns the stop line the first time the budget is passed (the session
    id is then kept in ``state["sid"]`` for ``close`` after delivery);
    ``None`` otherwise. Never raises.

    Synchronous on purpose: when it stops, the live session refuses further
    input (``stop_live_session_input``) before the caller awaits anything, so
    a follow-up queued in ``inject_when_idle`` (or a steer) can't be written
    while the stopping reply is still being sent. Either way the result is
    then marked accounted, releasing any follow-up waiting on the check.
    """
    if engine != "claude" or not session_id:
        return None
    try:
        return _decide_budget_stop(state, session_id)
    finally:
        with contextlib.suppress(Exception):
            from .runners.claude import note_turn_accounted

            note_turn_accounted(session_id)


def _decide_budget_stop(state: dict[str, Any], session_id: str) -> str | None:
    if state["sid"] is not None:
        return None  # already stopped (and input already refused)
    try:
        from .budget_gate import run_stop, run_stop_text
        from .runners.claude import get_live_session, stop_live_session_input
        from .runners.run_options import get_run_options

        live = get_live_session(session_id)
        if live is None or getattr(live, "closing", False):
            return None  # the run has already ended: nothing to stop
        stop = run_stop(
            state["run_cost"],
            get_run_options(),
            run_turns=state.get("run_turns", 0),
        )
        if stop is not None:
            # Before any await: nothing queued behind this reply may start
            # another paid turn. A follow-up refused here takes the resume
            # path — refused there too by the daily gate when the day's
            # budget is spent; after a per-run stop it starts a fresh run,
            # which has its own per-run budget.
            stop_live_session_input(session_id)
    except Exception:  # noqa: BLE001 — a budget check must never break delivery
        logger.warning("cost_budget.stop_check_failed", exc_info=True)
        return None
    if stop is None:
        return None
    state["sid"] = session_id
    logger.warning(
        "cost_budget.run_stopped",
        scope=stop[0],
        spent=round(stop[1], 4),
        budget=stop[2],
        run_cost=round(state["run_cost"], 4),
        session_id=session_id,
    )
    return run_stop_text(stop)


def _format_budget_suffix(alert: object) -> str:
    """Format a CostAlert as an inline suffix for the cost line."""
    level = getattr(alert, "level", "")
    ratio = getattr(alert, "ratio", 0.0)
    if level == "exceeded":
        return " \U0001f6d1 budget"  # 🛑
    if ratio > 0:
        return f" \u26a0\ufe0f {ratio:.0f}%"  # ⚠️
    return ""


def _export_error(error: str | None) -> str | None:
    """#1516: an engine's error text in /export, secrets masked as on the card."""
    return redact_error_secrets(error) if error else error


def _export_answer(answer: str | None, *, ok: bool | None) -> str | None:
    """#1516: a failed run's answer is usually the error text; a successful
    answer is the agent's own text, so it stays as written: the redactor also
    masks ``password: str`` in code and every URL parameter (#1715)."""
    return redact_error_secrets(answer) if answer and ok is False else answer


def _record_export_event(
    evt: UntetherEvent, resume: ResumeToken | None, *, channel_id: ChannelId = 0
) -> None:
    """Record an event for the /export command."""
    try:
        from .telegram.commands.export import record_session_event, record_session_usage

        session_id = resume.value if resume else None
        if not session_id and isinstance(evt, StartedEvent) and evt.resume:
            session_id = evt.resume.value
        if not session_id:
            return
        if isinstance(evt, ActionEvent) and evt.action.kind == "telemetry":
            # #819: per-frame status-line values are not session history.
            return
        if (
            isinstance(evt, ActionEvent)
            and evt.phase == "updated"
            and str(evt.action.id).startswith("claude.compaction.")
        ):
            # #819: the 30 s compacting heartbeats — the export keeps one
            # start and one finish per compaction.
            return
        event_dict: dict[str, Any] = {"type": evt.type}
        if isinstance(evt, StartedEvent):
            event_dict["engine"] = evt.engine
            event_dict["title"] = evt.title
            # #1410: Codex/Pi/OpenCode carry the model in meta, not the title.
            model = (evt.meta or {}).get("model")
            if isinstance(model, str) and model:
                event_dict["model"] = model
        elif isinstance(evt, ActionEvent):
            event_dict["phase"] = evt.phase
            event_dict["ok"] = evt.ok
            event_dict["action"] = {
                "id": evt.action.id,
                "kind": evt.action.kind,
                # #1516, #1715: an export file travels further than the card,
                # so secrets are masked on every row, whatever its outcome.
                "title": redact_error_secrets(evt.action.title),
            }
            if (evt.action.detail or {}).get("compaction") is True:
                # #1739: tells the finished compaction from thinking notes.
                event_dict["action"]["compaction"] = True
        elif isinstance(evt, CompletedEvent):
            event_dict["ok"] = evt.ok
            event_dict["answer"] = _export_answer(evt.answer, ok=evt.ok)
            event_dict["error"] = _export_error(evt.error)
            if evt.usage:
                record_session_usage(session_id, evt.usage, channel_id=channel_id)
        elif isinstance(evt, TurnEvent):
            # #418: a live session's later turns (follow-ups, wake turns).
            # The opening boundary marks the turn; the closing one carries
            # its answer, so it is recorded as that turn's ``completed``.
            if evt.phase == "completed" and evt.reason == "no_query":
                # #928: not a turn — the export drops its opening heading.
                event_dict = {"type": "turn_dropped"}
            elif evt.phase == "completed":
                event_dict = {
                    "type": "completed",
                    "ok": evt.ok,
                    "answer": _export_answer(evt.answer, ok=evt.ok),
                    "error": _export_error(evt.error),
                }
                if evt.usage:
                    # Session-cumulative for the live process, i.e. this
                    # run so far — what the export's "last run" line shows.
                    record_session_usage(session_id, evt.usage, channel_id=channel_id)
            else:
                event_dict["phase"] = evt.phase
            event_dict["turn"] = evt.turn
            event_dict["reason"] = evt.reason
        record_session_event(session_id, event_dict, channel_id=channel_id)
        if isinstance(evt, ActionEvent):
            logger.debug(
                "action.recorded",
                kind=evt.action.kind,
                title=evt.action.title,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "export_event.record_failed",
            error=str(exc),
            error_type=exc.__class__.__name__,
        )


def _note_export_running(
    resume: ResumeToken, running: bool, channel_id: ChannelId
) -> None:
    """#1789: /export's store never drops a session with a live run."""
    from .telegram.commands.export import set_session_running

    set_session_running(resume.value, running, channel_id=channel_id)


def _close_cancelled_actions(
    state: ProgressState, *, channel_id: ChannelId
) -> ProgressState:
    """#962's ✗ rows for a cancelled card, recorded for /export too (#1371),
    so the transcript no longer lists a stopped command as still running."""
    factory = EventFactory(engine=state.engine)
    for a in state.actions:
        if not a.completed:
            _record_export_event(
                factory.action_completed(
                    action_id=a.action.id,
                    kind=a.action.kind,
                    title=a.action.title,
                    ok=False,
                ),
                state.resume,
                channel_id=channel_id,
            )
    return close_open_actions(state)


def _record_export_cancelled(
    resume: ResumeToken | None, *, reason: str, channel_id: ChannelId
) -> None:
    """#1815: a run stopped before its ``CompletedEvent`` still ends in /export."""
    if resume is None or not resume.value:
        return
    try:
        from .telegram.commands.export import record_session_event

        record_session_event(
            resume.value,
            {"type": "cancelled", "reason": reason, "engine": resume.engine},
            channel_id=channel_id,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "export_event.record_failed",
            error=str(exc),
            error_type=exc.__class__.__name__,
        )


def _log_runner_event(evt: UntetherEvent) -> None:
    for line in render_event_cli(evt):
        logger.debug(
            "runner.event.cli",
            line=line,
            event_type=getattr(evt, "type", None),
            engine=getattr(evt, "engine", None),
        )


def _strip_resume_lines(text: str, *, is_resume_line: Callable[[str], bool]) -> str:
    prompt = "\n".join(
        line for line in text.splitlines() if not is_resume_line(line)
    ).strip()
    return prompt or "continue"


def _flatten_exception_group(error: BaseException) -> list[BaseException]:
    if isinstance(error, BaseExceptionGroup):
        flattened: list[BaseException] = []
        for exc in error.exceptions:
            flattened.extend(_flatten_exception_group(exc))
        return flattened
    return [error]


async def _close_runner_events(events: object) -> None:
    """Close a runner's event generator in the calling task.

    No new cancel scope around the close: while the generator is suspended
    at a ``yield`` inside its own task group (Claude's ``run_impl``), that
    group's scope is still this task's current scope, so a scope opened here
    would exit after it and anyio raises "Attempted to exit a cancel scope
    that isn't the current tasks's current cancel scope" (rc15 integration
    finding). Teardown under a pending cancel is the same path every
    ``/cancel`` already takes. The task group reports the close as a group
    of ``GeneratorExit``/cancellation, which is a clean close here.
    """
    aclose = getattr(events, "aclose", None)
    if aclose is None:
        return
    cancel_exc = anyio.get_cancelled_exc_class()
    try:
        await aclose()
    except BaseExceptionGroup as eg:
        leaves = _flatten_exception_group(eg)
        if not all(isinstance(e, (GeneratorExit, cancel_exc)) for e in leaves):
            raise
        logger.debug("runner.events_closed", leaves=len(leaves))


_RESUME_LINE_MARKER = "\n\n\u21a9\ufe0f "  # ↩️ with variation selector


# Telegram's message text limit; measured in UTF-16 code units here, which is
# never less than the character count Telegram applies.
_TELEGRAM_TEXT_LIMIT = 4096


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _code_entity(text: str, code: str | None, base: int = 0) -> list[dict[str, Any]]:
    """#1638: a ``code`` entity over *code*'s first occurrence in *text*
    (offset shifted by *base* UTF-16 units), or nothing."""
    if not code or code not in text:
        return []
    at = base + _utf16_len(text[: text.index(code)])
    return [{"type": "code", "offset": at, "length": _utf16_len(code)}]


def _insert_into_chunk(
    msg: RenderedMessage, insertion: str, *, code: str | None = None
) -> RenderedMessage:
    """Insert text before the message's resume line (or at its end if it has
    none), keeping its entities aligned: those after the insertion point (the
    resume line's ``code`` span) move by the inserted UTF-16 length. *code*
    (#1638) gets a ``code`` entity inside the inserted text."""
    text = msg.text
    # Only as the last line: an answer may contain the marker itself.
    idx = text.rfind(_RESUME_LINE_MARKER)
    if idx < 0 or "\n" in text[idx + len(_RESUME_LINE_MARKER) :]:
        idx = len(text)
    extra = dict(msg.extra)
    added = _code_entity(insertion, code, _utf16_len(text[:idx]))
    entities = extra.get("entities")
    if isinstance(entities, list) and entities:
        at = _utf16_len(text[:idx])
        delta = _utf16_len(insertion)
        shifted: list[Any] = []
        for entity in entities:
            if isinstance(entity, dict):
                entity = dict(entity)
                offset = entity.get("offset", 0)
                length = entity.get("length", 0)
                if offset >= at:
                    entity["offset"] = offset + delta
                elif offset + length > at:
                    # An answer ending in a code block: its entity covers the
                    # newline after it, which must not grow over the footer.
                    entity["length"] = at - offset
            shifted.append(entity)
        extra["entities"] = shifted
    if added:
        extra["entities"] = sorted(
            [*(extra.get("entities") or []), *added],
            key=lambda e: e.get("offset", 0) if isinstance(e, dict) else 0,
        )
    return RenderedMessage(text=text[:idx] + insertion + text[idx:], extra=extra)


def _append_review_card(
    msg: RenderedMessage, usage: Mapping[str, Any] | None, transport: Transport
) -> RenderedMessage:
    """#981: add the engine's review card (``usage[REVIEW_CARD_KEY]``) as a
    trailing follow-up message carrying its own buttons. The final's own
    chunks keep their markup, so the card is the only message with buttons."""
    card = review_card(dict(usage) if usage is not None else None)
    if card is None:
        return msg
    followups = msg.extra.get("followups")
    existing = (
        [f for f in followups if isinstance(f, RenderedMessage)]
        if isinstance(followups, list)
        else []
    )
    extra: dict[str, Any] = {
        "entities": [],
        "reply_markup": {"inline_keyboard": card["buttons"]},
    }
    card_id = card.get("id")
    if isinstance(card_id, str) and card_id:
        # #1074: remember where it landed, so a newer card can retire it.
        extra["on_sent"] = functools.partial(_note_review_card_sent, transport, card_id)
        extra["at_send"] = functools.partial(_review_card_at_send, card_id, extra)
        # No Approve under a plan of which a part didn't arrive.
        extra["on_incomplete"] = functools.partial(
            _incomplete_review_card, card_id, card["text"], extra
        )
    chunk = RenderedMessage(text=card["text"], extra=extra)
    return RenderedMessage(
        text=msg.text, extra={**msg.extra, "followups": [*existing, chunk]}
    )


def _review_card_at_send(card_id: str, extra: dict[str, Any]) -> RenderedMessage | None:
    """#1962: the card goes out behind the plan, which can take a while."""
    from .utils.antigravity_plan import refuse_if_stricter

    text = refuse_if_stricter(card_id)
    if text is None:
        return None
    return RenderedMessage(
        text=text, extra={**extra, "reply_markup": {"inline_keyboard": []}}
    )


def _incomplete_review_card(
    card_id: str, text: str, extra: dict[str, Any]
) -> RenderedMessage:
    from .utils.antigravity_plan import note_incomplete

    said = note_incomplete(card_id)
    if said is None:
        return RenderedMessage(text=text, extra=extra)
    keyboard = _without_approve(extra["reply_markup"])
    return RenderedMessage(text=said, extra={**extra, "reply_markup": keyboard})


async def _note_review_card_sent(
    transport: Transport, card_id: str, ref: MessageRef
) -> None:
    """#1074: remember where a card landed. #1506: a card retired while it
    was still queued (``/new`` before the outbox posted it) is closed now, and
    so is one whose chat became stricter in that time (#1962)."""
    from .utils.antigravity_plan import note_card_message, refuse_if_stricter

    note_card_message(card_id, int(ref.message_id))
    text = pop_pending_retire(card_id) or refuse_if_stricter(card_id)
    if text is None:
        note_review_card_ref(card_id, ref)
    else:
        await _edit_retired_card(transport, card_id, ref, text)


async def _edit_retired_card(
    transport: Transport, card_id: str, ref: MessageRef, text: str
) -> None:
    try:
        with message_kind("review_card"):
            await transport.edit(
                ref=ref,
                message=RenderedMessage(
                    text=text,
                    extra={"entities": [], "reply_markup": {"inline_keyboard": []}},
                ),
                wait=False,
            )
    except Exception:  # noqa: BLE001 — the old card is cosmetic
        logger.debug("review_card.retire_failed", card_id=card_id, exc_info=True)
        return
    logger.info("review_card.retired", card_id=card_id)


async def _retire_review_cards(
    transport: Transport, usage: Mapping[str, Any] | None
) -> None:
    """#1074: edit each card the engine says can no longer be answered (a
    newer plan replaced it) to its closing text, without buttons. A card not
    posted yet is closed when it lands (#1506); one sent before a restart
    is left for its tap to retire."""
    for card_id, text in retired_cards(dict(usage) if usage is not None else None):
        ref = pop_review_card_ref(card_id)
        if ref is None:
            note_pending_retire(card_id, text)
            continue
        await _edit_retired_card(transport, card_id, ref, text)


async def _close_dead_cards(transport: Transport, *tokens: ResumeToken | None) -> None:
    """#1925: a run that is over retired its conversation's open plan cards as it
    began. Cancelled, it had no final to say so, and they kept their buttons."""
    from .utils import antigravity_plan

    dead = antigravity_plan.dead_cards(t.value for t in tokens if t is not None)
    if dead:
        retired = antigravity_plan.retire(dead, "closed")
        await _retire_review_cards(transport, {RETIRED_CARDS_KEY: retired})


async def _queue_auto_approved(
    transport: Transport,
    usage: Mapping[str, Any] | None,
    *,
    reply_to: MessageRef | None,
) -> None:
    """#965 plan-auto: the card went out already approved; queue the
    approved run in the chat, the same follow-up an Approve tap queues."""
    card = review_card(dict(usage) if usage is not None else None)
    if card is None or card.get("auto_approve") is not True or reply_to is None:
        return
    from .utils import antigravity_plan

    card_id = str(card.get("id") or "")
    try:
        queued = await antigravity_plan.enqueue_approved(
            card_id, reply_to=reply_to.message_id
        )
    except Exception:  # noqa: BLE001 — the final is out either way
        logger.warning("codex.plan.auto_enqueue_failed", card_id=card_id, exc_info=True)
        return
    if queued:
        logger.info("codex.plan.auto_enqueued", card_id=card_id)
    elif queued is None:
        from .telegram.commands.antigravity_plan import hold_for_message

        await hold_for_message(transport, card_id)
    else:
        logger.warning("codex.plan.auto_enqueue_unavailable", card_id=card_id)


def _insert_footer_line(
    msg: RenderedMessage, insertion: str, *, code: str | None = None
) -> RenderedMessage:
    """Add a footer line (cost, budget alert, #702 outlier, usage) to a final.

    #770: a split final keeps chunk 1 in ``msg.text`` and the rest — the
    last of which carries the meta/resume footer — in ``extra["followups"]``,
    so the line goes into the LAST chunk, before its resume line. A line that
    would push that chunk past Telegram's limit is sent as its own trailing
    message instead of risking the whole final being rejected.
    """
    followups = msg.extra.get("followups")
    has_followups = (
        isinstance(followups, list)
        and bool(followups)
        and isinstance(followups[-1], RenderedMessage)
    )
    last = followups[-1] if has_followups else msg
    if not _show_info_line() and not last.extra.get("has_footer"):
        # #243: with no 🏷 line above it, the first footer line needs its own
        # gap from the answer.
        insertion = f"\n{insertion}"
        last = RenderedMessage(text=last.text, extra={**last.extra, "has_footer": True})
    if _utf16_len(last.text) + _utf16_len(insertion) > _TELEGRAM_TEXT_LIMIT:
        logger.warning(
            "final.footer_overflow",
            chunk_len=_utf16_len(last.text),
            insertion_len=_utf16_len(insertion),
        )
        extra_chunk = RenderedMessage(
            text=insertion.lstrip("\n"),
            extra={
                "entities": _code_entity(insertion.lstrip("\n"), code),
                "reply_markup": msg.extra.get("reply_markup"),
                "has_footer": True,
            },
        )
        return RenderedMessage(
            text=msg.text,
            extra={
                **msg.extra,
                "followups": [*(followups if has_followups else []), extra_chunk],
            },
        )
    updated = _insert_into_chunk(last, insertion, code=code)
    if not has_followups:
        return updated
    return RenderedMessage(
        text=msg.text, extra={**msg.extra, "followups": [*followups[:-1], updated]}
    )


# #814: Claude safeguard stops. The runner carries a per-turn tally on
# ``usage["safeguard"]``; the final gets a footer flag and, once per
# session, a pointer to the guidance (bounded, oldest evicted first).
SAFEGUARD_CVP_URL = (
    "https://support.claude.com/en/articles/"
    "14604842-real-time-cyber-safeguards-on-claude"
)
SAFEGUARD_FALLBACK_URL = (
    "https://code.claude.com/docs/en/model-config#automatic-model-fallback"
)
_SAFEGUARD_HINTED: dict[str, None] = {}
_SAFEGUARD_HINTED_MAX = 512


def _safeguard_usage(usage: Mapping[str, Any] | None) -> dict[str, Any] | None:
    raw = (usage or {}).get("safeguard")
    if not isinstance(raw, dict):
        return None
    stops = raw.get("stops")
    if not isinstance(stops, int) or isinstance(stops, bool) or stops <= 0:
        return None
    return raw


# #1240: Codex skipped an untrusted project's .codex/ folder. The progress row
# isn't kept in the final, so the runner flags ``usage["project_config_untrusted"]``.
_UNTRUSTED_PROJECT_FOOTER = (
    "\n\N{WARNING SIGN}\N{VARIATION SELECTOR-16} Codex skipped this project's"
    " .codex/ settings (untrusted): https://littlebearapps.com/help/untether/"
    "troubleshooting/#codex-ignores-my-projects-mcp-servers-or-codexconfigtoml"
)


# #835: unattended (cron / webhook) runs. The runner carries the turn's
# denials on ``usage["unattended"]``; the final gets one footer line and, once
# per trigger per process, what to change (bounded, oldest evicted first).
_UNATTENDED_HINTED: dict[str, None] = {}
_UNATTENDED_HINTED_MAX = 256
_UNATTENDED_ASK_CLASS_MODES = frozenset({"auto", "bypassPermissions"})


def _unattended_usage(usage: Mapping[str, Any] | None) -> dict[str, Any] | None:
    raw = (usage or {}).get("unattended")
    if not isinstance(raw, dict):
        return None
    denied = raw.get("denied")
    if isinstance(denied, dict) and denied:
        return raw
    if raw.get("read_only") and str(raw.get("trigger") or "?") not in (
        _UNATTENDED_HINTED
    ):
        return raw  # #1525: a read-only tier with nothing denied, once per trigger
    return None


def _webhook_unattended_hint(source: object) -> str:
    """#1159: a Claude webhook's remedy, naming where its mode came from
    (``usage["unattended"]["mode_source"]``, set by the runner)."""
    fix = "set /planmode plan-auto or auto in this chat, or pre-approve the tools"
    if source == "chat":
        return f"this webhook uses this chat's permission mode \N{EM DASH} {fix}"
    if source == "engine_config":
        return (
            "this webhook uses [engines.claude] permission_mode in untether.toml "
            f"(this chat has none set) \N{EM DASH} change it there, {fix}"
        )
    if source == "trigger":
        return (
            "this webhook sets its own permission_mode \N{EM DASH} change it on "
            "the webhook in untether.toml, or pre-approve the tools"
        )
    if source == "strict_defaults":  # #1701
        return (
            '[triggers] webhook_defaults = "strict" runs this webhook in '
            "Claude's default mode \N{EM DASH} set engine and permission_mode on "
            "the webhook in untether.toml, or pre-approve the tools with its "
            "allowed_tools"
        )
    if source == "webhook_guard":
        return (
            "webhooks never inherit bypassPermissions, so this one ran in "
            f"default mode \N{EM DASH} {fix}"
        )
    return (
        "webhooks use the chat's /planmode, else [engines.claude] permission_mode in "
        f"untether.toml \N{EM DASH} {fix}"
    )


def _unattended_footer(unattended: Mapping[str, Any]) -> str:
    """``🔒 unattended (cron:x) · denied Write (x2), ExitPlanMode — nobody to
    approve`` plus, the first time a trigger hits it, what to change."""
    trigger = str(unattended.get("trigger") or "?")
    parts = []
    denied: Mapping[str, Any] = unattended.get("denied") or {}
    for tool, count in denied.items():
        n = count if isinstance(count, int) and not isinstance(count, bool) else 1
        parts.append(f"{tool} \N{MULTIPLICATION SIGN}{n}" if n > 1 else str(tool))
    if parts:
        line = (
            f"\n\N{LOCK} unattended ({trigger}) \N{MIDDLE DOT} denied "
            f"{', '.join(parts)} \N{EM DASH} nobody to approve"
        )
    else:  # #1525
        line = (
            f"\n\N{LOCK} unattended ({trigger}) \N{MIDDLE DOT} read-only "
            f"({unattended.get('read_only')}) \N{EM DASH} writes fail, nobody to "
            "approve them"
        )
    if trigger in _UNATTENDED_HINTED:
        return line
    _UNATTENDED_HINTED[trigger] = None
    while len(_UNATTENDED_HINTED) > _UNATTENDED_HINTED_MAX:
        _UNATTENDED_HINTED.pop(next(iter(_UNATTENDED_HINTED)))
    custom = unattended.get("hint")
    if isinstance(custom, str) and custom:
        # #981: the engine knows its own remedy (Antigravity's modes differ).
        hint = custom
    elif unattended.get("mode") in _UNATTENDED_ASK_CLASS_MODES:
        hint = (
            "these always ask (an ask rule, a hook, a tool that needs a person, "
            "or auto mode falling back after repeated blocks) \N{EM DASH} "
            "change the rule or run it attended"
        )
    elif trigger.startswith("webhook:"):
        hint = _webhook_unattended_hint(unattended.get("mode_source"))
    else:
        hint = (
            "set permission_mode on the cron (plan-auto, auto or "
            "bypassPermissions), or pre-approve the tools"
        )
    return f"{line}\n\N{ELECTRIC LIGHT BULB} {hint}"


def _safeguard_footer(safeguard: Mapping[str, Any], session_key: str | None) -> str:
    """``🛡️ safeguards stopped N response(s) · <outcome>`` plus, the first
    time a session sees one, a guidance link: the Cyber Verification
    Program for category ``cyber``, else the fallback-model docs."""
    stops = int(safeguard["stops"])
    noun = "response" if stops == 1 else "responses"
    line = f"\n\N{SHIELD}\N{VARIATION SELECTOR-16} safeguards stopped {stops} {noun}"
    label = safeguard.get("outcome_label")
    if isinstance(label, str) and label:
        line += f" · {label}"
    key = session_key or ""
    if key and key in _SAFEGUARD_HINTED:
        return line
    if key:
        _SAFEGUARD_HINTED[key] = None
        while len(_SAFEGUARD_HINTED) > _SAFEGUARD_HINTED_MAX:
            _SAFEGUARD_HINTED.pop(next(iter(_SAFEGUARD_HINTED)))
    if safeguard.get("category") == "cyber":
        hint = f"about cyber safeguards: {SAFEGUARD_CVP_URL}"
    else:
        hint = f"about fallback models: {SAFEGUARD_FALLBACK_URL}"
    return f"{line}\n\N{ELECTRIC LIGHT BULB} {hint}"


def _safeguard_empty_body(safeguard: Mapping[str, Any]) -> str:
    """The body for a stopped, not-retried turn with no answer — explains
    the silence instead of rendering an empty error."""
    model = safeguard.get("model")
    if isinstance(model, str) and model:
        who = f"{model}'s safeguards"
    else:
        who = "Anthropic's safeguards"
    return (
        f"\N{SHIELD}\N{VARIATION SELECTOR-16} {who} stopped this response and "
        "it wasn't retried, so there is no answer. Rephrasing the request, "
        "or switching model with /model, may help."
    )


def _compaction_usage(usage: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """#819: the runner's ``usage["compaction"]`` (Claude), or None."""
    raw = (usage or {}).get("compaction")
    return raw if isinstance(raw, dict) else None


_COMPACTIONS_TELEMETRY_ID = "untether.compactions"


async def _with_compaction_counts(
    events: AsyncIterator[UntetherEvent],
    *,
    engine: str,
    resume: ResumeToken | None,
) -> AsyncIterator[UntetherEvent]:
    """#1182: the session compaction count, at the one ``runner.run`` call site.

    Yields every runner event unchanged. A completed ``ActionEvent`` whose
    ``detail["compaction"] is True`` (each runner flags only a *successful*
    compaction) bumps the session ledger once per action id, then a
    ``telemetry`` event ``{"compactions": n}`` follows it. Each
    ``StartedEvent`` and live ``TurnEvent(started)`` is followed by the
    ledger's count when it is above 0, so a resumed run and a fresh live-turn
    tracker show it from the start. Telemetry is never exported and never
    forces a turn's progress message. Ledger errors are logged, never raised.
    """
    from .session_costs import get_session_cost_ledger

    session_id = resume.value if resume is not None and resume.value else None
    counted: set[str] = set()
    factory = EventFactory(engine=engine)

    def telemetry(count: int) -> ActionEvent:
        return factory.action_updated(
            action_id=_COMPACTIONS_TELEMETRY_ID,
            kind="telemetry",
            title="compactions",
            detail={"compactions": count},
        )

    try:
        async for evt in events:
            yield evt
            count = 0
            try:
                if isinstance(evt, StartedEvent):
                    session_id = evt.resume.value or session_id
                    if session_id:
                        count = get_session_cost_ledger().compactions(
                            engine, session_id
                        )
                elif isinstance(evt, TurnEvent) and evt.phase == "started":
                    if session_id:
                        count = get_session_cost_ledger().compactions(
                            engine, session_id
                        )
                elif (
                    isinstance(evt, ActionEvent)
                    and evt.phase == "completed"
                    and (evt.action.detail or {}).get("compaction") is True
                    and session_id
                ):
                    action_id = str(evt.action.id or "")
                    if action_id not in counted:
                        counted.add(action_id)
                        count = get_session_cost_ledger().bump_compactions(
                            engine, session_id
                        )
                        logger.info(
                            "session.compaction_counted",
                            engine=engine,
                            session_id=session_id,
                            count=count,
                            action_id=action_id,
                        )
            except Exception:  # noqa: BLE001 — accounting must never break delivery
                logger.warning("session.compaction_count_failed", exc_info=True)
                count = 0
            if count > 0:
                yield telemetry(count)
    finally:
        # #614: close the runner's generator in this (the bridge's) task.
        await _close_runner_events(events)


def _compaction_manual_success(usage: Mapping[str, Any] | None) -> bool:
    """#819 §4.5: the narrow exemption from the #596/#631 empty-result
    recovery — only a successful *manual* compaction (the runner checks
    manual trigger + ``success`` + not an error). Auto or failed
    compactions keep the anomaly path, so a poisoned session that
    auto-compacts on resume still reaches quarantine."""
    compaction = _compaction_usage(usage)
    return compaction is not None and compaction.get("manual_success") is True


def _compaction_empty_body(compaction: Mapping[str, Any]) -> str:
    """The body of a successful ``/compact`` — its result is 0-turn and
    empty by design, which would otherwise render as an ``error`` final."""
    body = "\N{COMPRESSION}\N{VARIATION SELECTOR-16} Context compacted"
    pre = compaction.get("pre_tokens")
    post = compaction.get("post_tokens")
    if isinstance(pre, int) and not isinstance(pre, bool):
        if isinstance(post, int) and not isinstance(post, bool):
            body += f" · {format_tokens(pre)} → {format_tokens(post)} tokens"
        else:
            body += f" · {format_tokens(pre)} tokens before"
    trigger = compaction.get("trigger")
    if isinstance(trigger, str) and trigger:
        body += f" ({trigger})"
    return body


# #1196: the stall watchdog's cancel notices. The reason codes
# (``max_warnings``, untether#322 / claude-code#39700) go to the log only.
_AUTO_CANCEL_NOTICE = (
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} Auto-cancelled: this run"
    " stopped making progress. Send your message again to carry on; if it"
    " keeps happening, /new starts a fresh session."
)
_STUCK_AFTER_TOOL_RESULT_NOTICE = (
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} Auto-cancelled: the engine"
    " stopped responding after a tool finished. Send your message again to"
    " carry on; if it keeps happening, /new starts a fresh session."
)
# #1196: a runner exception with no message. The class name stays in the log.
_NO_DETAIL_ERROR = "Untether hit an unexpected error with no details."


def _format_error(error: BaseException) -> str:
    cancel_exc = anyio.get_cancelled_exc_class()
    flattened = [
        exc
        for exc in _flatten_exception_group(error)
        if not isinstance(exc, cancel_exc)
    ]
    if len(flattened) == 1:
        return str(flattened[0]) or _NO_DETAIL_ERROR
    if not flattened:
        return str(error) or _NO_DETAIL_ERROR
    messages = [str(exc) for exc in flattened if str(exc)]
    if not messages:
        return str(error) or _NO_DETAIL_ERROR
    if len(messages) == 1:
        return messages[0]
    return "\n".join(messages)


@dataclass(frozen=True, slots=True)
class IncomingMessage:
    channel_id: ChannelId
    message_id: MessageId
    text: str
    reply_to: MessageRef | None = None
    thread_id: ThreadId | None = None


@dataclass(frozen=True, slots=True)
class ExecBridgeConfig:
    transport: Transport
    presenter: Presenter
    final_notify: bool
    min_render_interval: float = 0.0
    send_file: Callable[..., Awaitable[Any]] | None = None
    outbox_config: Any | None = None


@dataclass(slots=True)
class RunningTask:
    resume: ResumeToken | None = None
    resume_ready: anyio.Event = field(default_factory=anyio.Event)
    cancel_requested: anyio.Event = field(default_factory=anyio.Event)
    done: anyio.Event = field(default_factory=anyio.Event)
    # #1980: the chat's next message may resume the session: with ``done``, or
    # once a stopped goal is paused.
    session_free: anyio.Event = field(default_factory=anyio.Event)
    context: RunContext | None = None
    # #690: live ProgressEdits for this run — exposes the engine subprocess
    # PID (edits.pid) so the drain's self-restart evidence scan can walk the
    # run's process tree.
    edits: ProgressEdits | None = None
    # #826: the originating message's thread (topic) — scopes /new and /cancel
    thread_id: ThreadId | None = None
    # #1159: the run's engine, known before its session is — the drain-timeout
    # notice names it ("starting /codex"), never a hardcoded /claude.
    engine: str | None = None
    # #1176: the run's final has been handed to the transport.
    final_sent: bool = False
    # #1125: why Untether itself stopped the run (``"max_elapsed"``: a
    # trigger's time limit); None for a user's /cancel.
    stop_reason: str | None = None
    # #1412: the time limit only closed an answered session with nothing in
    # flight (no work was stopped).
    stopped_idle: bool = False
    # #1732: set by /new (after a /cancel too): nothing may run on in its live
    # session, not even a turn that opens while the close is finishing.
    reset: anyio.Event = field(default_factory=anyio.Event)
    # #1867: follow-ups cancelled from their own card before their turn opened
    # (card -> the message it answers): the run's end marks the card cancelled.
    cancelled_followups: dict[MessageRef, MessageRef] = field(default_factory=dict)
    # #1877: a typed /cancel left its reply to the session's closing notices.
    cancel_reply_due: bool = False


RunningTasks = dict[MessageRef, RunningTask]


async def _send_or_edit_message(
    transport: Transport,
    *,
    channel_id: ChannelId,
    message: RenderedMessage,
    edit_ref: MessageRef | None = None,
    reply_to: MessageRef | None = None,
    notify: bool = True,
    replace_ref: MessageRef | None = None,
    thread_id: ThreadId | None = None,
) -> tuple[MessageRef | None, bool]:
    msg = message
    followups = message.extra.get("followups")
    if followups:
        extra = dict(message.extra)
        if reply_to is not None:
            extra.setdefault("followup_reply_to_message_id", reply_to.message_id)
        if thread_id is not None:
            extra.setdefault("followup_thread_id", thread_id)
        extra.setdefault("followup_notify", notify)
        msg = RenderedMessage(text=message.text, extra=extra)
    if edit_ref is not None:
        logger.debug(
            "transport.edit_message",
            channel_id=edit_ref.channel_id,
            message_id=edit_ref.message_id,
            rendered=msg.text,
        )
        edited = await transport.edit(ref=edit_ref, message=msg)
        if edited is not None:
            return edited, True
        logger.warning(
            "transport.edit_failed_fallback_send",
            channel_id=channel_id,
            edit_message_id=edit_ref.message_id,
        )

    logger.debug(
        "transport.send_message",
        channel_id=channel_id,
        reply_to_message_id=reply_to.message_id if reply_to else None,
        rendered=msg.text,
    )
    sent = await transport.send(
        channel_id=channel_id,
        message=msg,
        options=SendOptions(
            reply_to=reply_to,
            notify=notify,
            replace=replace_ref,
            thread_id=thread_id,
        ),
    )
    return sent, False


@dataclass(frozen=True, slots=True)
class _PendingRequestInfo:
    """#919: what the pending control request is, for the reminder copy.

    ``kind``: ``question`` (AskUserQuestion), ``plan`` (ExitPlanMode / Pause
    & Outline hold / ``da:`` discuss approval), ``tool`` (any other tool
    permission, incl. hook callbacks with no tool name) or ``unknown``.
    """

    kind: str
    request_id: str | None = None
    tool_name: str | None = None
    question: str | None = None
    answerable_by_text: bool = True


_ASK_TITLE_PREFIX_RE = re.compile(r"^❓\s*(?:Question \d+ of \d+:\s*)?")


def _trim_line(text: str, limit: int) -> str:
    """#919: first line of ``text``, stripped, truncated to ``limit`` chars
    (``…`` included)."""
    line = (text or "").strip().split("\n", 1)[0].strip()
    if len(line) > limit:
        return line[: max(0, limit - 1)] + "…"
    return line


def _approval_reminder_headline(
    info: _PendingRequestInfo | None, mins: int, wait_s: int | None = None
) -> str:
    """#919: user-facing headline for the pending-approval stall reminder.

    *wait_s*: when the engine gives up on the request (#1831)."""
    tail = "The session is paused, not stuck."
    kind = info.kind if info is not None else "unknown"
    if wait_s is not None:
        outcome = (
            "the agent carries on without an answer"
            if kind == "question"
            else "the request is denied"
        )
        tail += f" Once it has waited {_format_hold_span(wait_s)}, {outcome}."
    if kind == "question":
        how = (
            "tap an option above or reply with your answer"
            if info is None or info.answerable_by_text
            else "tap an option above"
        )
        return f"⏳ Waiting for your answer ({mins} min) — {how}. {tail}"
    if kind == "plan":
        return (
            f"⏳ Waiting for you to approve the plan ({mins} min) — tap a "
            f"button above. {tail}"
        )
    tool = _trim_line(info.tool_name or "", 40) if info is not None else ""
    if kind == "tool" and tool:
        return (
            f"⏳ Waiting for your approval to use {tool} ({mins} min) — tap "
            f"Approve or Deny above. {tail}"
        )
    return f"⏳ Waiting for your approval ({mins} min) — tap a button above. {tail}"


# #953: /proc states — T/t stopped or traced, D uninterruptible I/O wait.
_STOPPED_PROC_STATES = frozenset({"T", "t"})
_BLOCKED_PROC_STATES = frozenset({"D"})
# #953: engines whose child processes are real work (Agent subagents, Bash
# tools), not a permanent wrapper binary or MCP servers.
_CHILD_WORK_ENGINES = frozenset({"claude"})


def engine_background_busy(engine_state: Any) -> bool:
    """Engine-neutral "has live background work" (#346 gate; #558 REVIEW-2 B1).

    A state with its own callable ``has_live_background_work`` method
    (Antigravity) answers for itself; a Claude ``ClaudeStreamState`` goes
    through Claude's module function exactly as before; anything else is
    False. Never raises — the stall monitor's call site has no ``try``.
    """
    if engine_state is None:
        return False
    try:
        method = getattr(engine_state, "has_live_background_work", None)
        if callable(method):
            return bool(method())
        from .runners.claude import ClaudeStreamState, has_live_background_work

        if isinstance(engine_state, ClaudeStreamState):
            return bool(has_live_background_work(engine_state))
    except Exception as exc:  # noqa: BLE001 - monitor loop must not die
        logger.debug("engine_background_busy.probe_failed", error=str(exc))
    return False


def stream_holds_background(stream: Any) -> bool:
    """#1412: a live session still holding background work for its run."""
    engine_state = getattr(stream, "engine_state", None)
    return bool(getattr(engine_state, "live_mode", False)) and engine_background_busy(
        engine_state
    )


# #1077, #1714: the engine's name in messages about what it asked.
ENGINE_NAMES = {
    "claude": "Claude Code",
    "antigravity": "Antigravity",
    "codex": "Codex",
}


def question_notify_text(engine: str) -> str:
    return f"Question from {ENGINE_NAMES.get(engine, engine)}"


class ProgressEdits:
    def __init__(
        self,
        *,
        transport: Transport,
        presenter: Presenter,
        channel_id: ChannelId,
        progress_ref: MessageRef | None,
        tracker: ProgressTracker,
        started_at: float,
        clock: Callable[[], float],
        last_rendered: RenderedMessage | None,
        resume_formatter: Callable[[ResumeToken], str] | None = None,
        label: str = "working",
        context_line: str | None = None,
        thread_id: ThreadId | None = None,
        min_render_interval: float = 0.0,
        sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
    ) -> None:
        self.transport = transport
        self.presenter = presenter
        self.channel_id = channel_id
        self.progress_ref = progress_ref
        self.tracker = tracker
        self.started_at = started_at
        self.clock = clock
        self.last_rendered = last_rendered
        self.resume_formatter = resume_formatter
        self.label = label
        self.context_line = context_line
        self.thread_id = thread_id
        self._approval_notified: bool = False
        self._approval_notify_ref: MessageRef | None = None
        # #1319: which approval a push belongs to. Bumped once that approval
        # is answered or the run/turn ends, so a push landing later is stale.
        self._approval_notify_seq: int = 0
        # #1793: whose buttons the card shows, to push again when it moves on.
        self._approval_card_request_id: str | None = None
        self._approval_moved_notify_delay_s: float = 5.0
        self._run_loop_done = anyio.Event()
        # #920: the pending-approval stall reminder is owned like
        # ``_approval_notify_ref``: one visible copy (a refire replaces it),
        # deleted once its request resolves or the run/turn ends.
        self._approval_reminder_ref: MessageRef | None = None
        # #1817: this run's or turn's pushes and reminders, to forget at its end.
        self._notices: list[int] = []
        self._approval_reminder_request_id: str | None = None
        # #1711: the latest stall notice, owned the same way. Not in
        # ``_EPHEMERAL_MSGS``: its hourly sweep would forget a long run's.
        self._stall_notice_ref: MessageRef | None = None
        # #920: reminder-specific "first reminder already sent" flag. Picks
        # the 10-min vs 30-min approval threshold; reset whenever no approval
        # is pending so each approval in a run gets its own 10-min reminder.
        # (``_last_approval_pending_emit_at`` stays the #526 log-pacing clock,
        # shared with the rate-limit / api-retry / compacting waits.)
        self._approval_first_reminder_sent: bool = False
        self._approval_reminded_at: float = 0.0
        # #591: set once the final answer has been (or is about to be)
        # delivered ahead of subprocess exit. Suppresses further progress
        # repaints and the #470 post-result closing message so neither can
        # overwrite or trail the already-delivered answer.
        self._finalizing: bool = False
        # #776: True for the run's own ProgressEdits (not a follow-up turn's).
        self.run_level: bool = False
        self._min_render_interval = min_render_interval
        self._sleep = sleep
        self._last_render_at: float = 0.0
        self._has_rendered: bool = False
        # #948: held while a repaint is handed to the transport;
        # ``stop_repaints`` takes it so a final edit is ordered after it.
        self._edit_lock = anyio.Lock()
        # #1812: the lock is held for the "queued" → "starting" edit.
        self.starting_card: bool = False
        self._last_event_at: float = clock()
        self._stall_warned: bool = False
        self._stall_warn_count: int = 0
        self._total_stall_warn_count: int = 0
        self._last_stall_warn_at: float = 0.0
        self._peak_idle: float = 0.0
        # #787: the longest event gap seen while a live Claude session sat
        # between turns. Kept apart from ``_peak_idle`` so that metric keeps
        # meaning "longest stall"; a live-idle hold is silent by design.
        self._peak_live_idle: float = 0.0
        # #811: live-session turn boundaries, fed by run_runner_with_cancel.
        # The run-level ``_last_event_at`` freezes during follow-up / wake
        # turns (their events go to the turn router), so the live-idle gap is
        # measured from the later of the last run event and the last turn's
        # completion, and never accrues while a turn is open.
        self._live_idle_baseline: float | None = None
        self._turn_active: bool = False
        self._live_idle_logged: bool = False
        self._prev_diag: Any = None
        # #650/#593: clock() timestamp of the last stall tick that observed
        # the subprocess alive. Once the process is gone every /proc-derived
        # liveness field collapses to None, so this is the only way the
        # cancel-decision logs can say how recently the process existed.
        self._last_alive_at: float | None = None
        self._stall_check_interval: float = 60.0
        self._stall_repeat_seconds: float = 180.0
        self._prev_recent_events: list[tuple[float, str]] | None = None
        self._frozen_ring_count: int = 0
        # #481: heartbeat tick cadence. The stall monitor loop sleeps
        # ``min(_heartbeat_interval, _stall_check_interval)`` per tick, so
        # in production ticks fire every 30 s instead of 60 s; the stall
        # threshold + ``_stall_repeat_seconds`` wall-clock gates still
        # control warning frequency unchanged.
        self._heartbeat_interval: float = 30.0
        # #481: bash grace window for the stall_bash_grace_suppressed branch.
        self._bash_grace_seconds: float = 60.0
        # Stuck-after-tool_result detector (#322). Instance overrides of the
        # class-level defaults, populated from WatchdogSettings in
        # handle_message.
        self._stuck_after_tool_result_enabled: bool = False
        self._stuck_after_tool_result_timeout: float = 300.0
        self._stuck_after_tool_result_recovery_enabled: bool = True
        self._stuck_after_tool_result_recovery_delay: float = 60.0
        self._stuck_state: _StuckAfterToolResultState | None = None
        # #333 Tier 2: one-shot guard so we only log the limbo detection
        # once per session, not on every 60 s stall tick.
        self._post_result_limbo_logged: bool = False
        # #526: pacing for the ``subprocess.approval_pending`` INFO event so
        # an approval-waiting session emits at most every 30 min — gives
        # operators a heartbeat without padding warn-filters with WARNs
        # that would otherwise fire identically to genuine stalls.
        self._last_approval_pending_emit_at: float = 0.0
        self.pid: int | None = None
        self.stream: Any = None  # JsonlStreamState, set from run_runner_with_cancel
        self.cancel_event: anyio.Event | None = None  # threaded from RunningTask
        # Render-wakeup counter: bumped by engine events AND by Untether's
        # own repaints (heartbeats, stall-path refreshes). ``_run_loop``
        # repaints whenever it differs from ``rendered_seq``.
        self.event_seq = 0
        self.rendered_seq = 0
        self._render_failed_logged: bool = False  # #1221: warn once per run
        # #994: engine events this monitor has received, and nothing else —
        # the ``no_pid_no_events`` auto-cancel's "never started" signal.
        self.engine_event_count = 0
        self._outline_sent: bool = False
        self._outline_action: str | None = None  # whose outline that was
        # False when no part with buttons got through: the rescue takes over.
        self._outline_answerable: bool = True
        self._outline_refs: list[MessageRef] = []
        self._outline_just_resolved: bool = False
        self.signal_send, self.signal_recv = anyio.create_memory_object_stream(1)
        # #777: renders the pre-result "⏳ background (N)" block (markdown)
        # from the run's native task map; None when off / not Claude.
        self.background_provider: Callable[[], str | None] | None = None
        # #684: detect-only ``control_request.unanswerable``. The probe
        # returns the control callbacks visible on the run's messages (plus
        # "outline" while an outline message is up); None = unknown, so only
        # ``no_session_writer`` can fire. Wired by ``handle_message``.
        self.control_surface_probe: Callable[[], frozenset[str]] | None = None
        self._detect_unanswerable: bool = True
        self._unanswerable_warned: set[str] = set()
        # #837: flagged requests whose WARN waits for the CLI probe.
        self._cli_probe: bool = False
        self._cli_probe_due: list[tuple[Any, list[str], dict[str, Any]]] = []
        # #929: standalone pushed approval messages for requests with no
        # visible keyboard (a background agent asking while live-idle). Owned
        # by the run-level edits; follow-up turn edits get a read-only
        # reference so their approval state ignores surfaced requests.
        self.orphan_approvals: OrphanApprovalSurface | None = None

    @property
    def has_outline_messages(self) -> bool:
        """#684: True exactly while this run's Pause & Outline messages (and
        their Approve/Deny buttons) are on screen. Unlike ``_OUTLINE_REGISTRY``
        it is not TTL-swept after an hour."""
        return bool(self._outline_refs) and self._outline_answerable

    def _background_block(self) -> str | None:
        provider = self.background_provider
        if provider is None:
            return None
        try:
            return provider()
        except Exception:  # noqa: BLE001 — cosmetic; never break a render
            logger.debug("progress_edits.background_block_failed", exc_info=True)
            return None

    async def run(self) -> None:
        if self.progress_ref is None:
            # #1284: no card to repaint, but the run still needs its stall
            # watchdog (notices and auto-cancel are separate messages).
            await self._stall_monitor()
            return
        stall_scope = anyio.CancelScope()

        async def _monitor() -> None:
            with stall_scope:
                await self._stall_monitor()

        async with anyio.create_task_group() as bg_tg:
            bg_tg.start_soon(_monitor)
            await self._run_loop(bg_tg)
            self._run_loop_done.set()
            stall_scope.cancel()

    def _heartbeat_tick(self) -> None:
        """#481: per-tick visibility refresh.

        Runs on EVERY monitor loop tick (both heartbeat-only and stall-check
        ticks). Three responsibilities, none of which touch stall counters:

        1. Mutate ``action.detail['countdown_s']`` for any open
           ScheduleWakeup/Monitor action whose deadline lives in
           ``engine_state.live_wakeups`` / ``live_monitors``. The verbose
           detail formatter reads this on the next render.
        2. Fire the post-result closing message exactly once when the
           Claude watchdog has stamped ``post_result_closed_at`` (#470).
        3. Bump ``event_seq`` to wake the render loop when any open action
           is older than 60 s — this keeps the elapsed-time tail current
           in the chat (otherwise the message looks frozen during long
           BashOutput polling cycles).
        4. (#777) refresh a live background-task block.
        5. (#954) otherwise, re-render when nothing has for a heartbeat
           interval, so the header's elapsed time keeps moving while the
           engine generates silently — before its first event too (#1017).
        """
        stream = self.stream
        engine_state = getattr(stream, "engine_state", None) if stream else None
        live_wakeups = (
            getattr(engine_state, "live_wakeups", None) if engine_state else None
        )
        live_monitors = (
            getattr(engine_state, "live_monitors", None) if engine_state else None
        )
        now = self.clock()
        # 1) Countdown mutation — ScheduleWakeup + Monitor.
        if live_wakeups or live_monitors:
            for action_state in self.tracker._actions.values():
                if action_state.completed:
                    continue
                aid = str(action_state.action.id or "")
                if not aid:
                    continue
                deadline: float | None = None
                if live_wakeups and aid in live_wakeups:
                    deadline = live_wakeups[aid]
                elif live_monitors and aid in live_monitors:
                    deadline = live_monitors[aid]
                if deadline is None:
                    continue
                # Deadline 0.0 = unknown → leave countdown_s unset so the
                # formatter falls back to delaySeconds-from-input rendering.
                if deadline > 0:
                    action_state.action.detail["countdown_s"] = max(0.0, deadline - now)

        # 2) Post-result closing message — one-shot. Skipped once the final
        # answer was delivered early (#591): the closing notice exists to
        # give feedback while the user is still waiting for the answer, so
        # it is pure noise after delivery.
        if (
            engine_state is not None
            and not self._finalizing
            and getattr(engine_state, "post_result_closed_at", None) is not None
            and not getattr(engine_state, "post_result_closing_sent", False)
        ):
            mins = int(getattr(engine_state, "post_result_idle_minutes", 0.0))
            text = f"✓ turn complete · session closed after {mins}m idle"
            with contextlib.suppress(
                anyio.WouldBlock,
                anyio.BrokenResourceError,
                anyio.ClosedResourceError,
            ):
                self.signal_send.send_nowait(None)
            # Schedule the actual transport.send via the run loop's task
            # group — the heartbeat tick is sync inside _stall_monitor's
            # async loop, so we just stash a flag and let the caller fire
            # the actual send (next tick reads post_result_closing_sent).
            engine_state.post_result_closing_sent = True
            # Hand the message off to the bridge's async send via a
            # one-element queue field.
            self._pending_closing_message = text

        # 4) #777: live background tasks report progress via system events
        #    that produce no Untether event — refresh their block (elapsed,
        #    tokens, current step) on the heartbeat.
        if not self._finalizing and self._background_block() is not None:
            self._bump_heartbeat()
            return

        # 3) Long-running tail refresh — bump event_seq so the renderer
        #    redraws with the fresh elapsed-time tail.
        for action_state in self.tracker._actions.values():
            if action_state.completed:
                continue
            if action_state.started_at == 0.0:
                continue
            if (now - action_state.started_at) > 60.0:
                self._bump_heartbeat()
                return

        # 5) #954: an engine generating silently (no events, no open action)
        #    would otherwise leave the header's elapsed time frozen. Re-render
        #    once nothing has repainted for a full heartbeat interval, so a
        #    busy run gains no edits and a silent one gains one per interval
        #    (30 s default) — well inside Telegram's edit budget.
        #    #1017: no engine event is needed first. A live follow-up turn
        #    has its own ``ProgressEdits`` and a tool-free one emits nothing
        #    until its answer, so it read ``0s`` throughout. (The gate that
        #    was here protected ``no_pid_no_events``, which now counts engine
        #    events itself — #994.)
        if (
            not self._finalizing
            and not self._is_live_session_idle()
            and now - self._last_render_at >= self._heartbeat_interval
        ):
            self._bump_heartbeat()

    async def _flush_pending_closing_message(self) -> None:
        """#470: send the one-shot post-result closing Telegram message.

        Called from _stall_monitor after _heartbeat_tick. Idempotent — the
        ``_pending_closing_message`` field is None except for the single
        tick after the watchdog stamps post_result_closed_at.
        """
        text = getattr(self, "_pending_closing_message", None)
        if not text:
            return
        self._pending_closing_message = None
        try:
            await self.transport.send(
                channel_id=self.channel_id,
                message=RenderedMessage(text=text),
                options=SendOptions(thread_id=self.thread_id),
            )
        except Exception:  # noqa: BLE001
            logger.debug(
                "progress_edits.post_result_closing_send_failed", exc_info=True
            )

    # #593: cancel-enforcement tuning. Class-level so tests can shrink them.
    _CANCEL_ESCALATION_S: float = 30.0
    _CANCEL_ESCALATION_POLL_S: float = 0.5
    _CANCEL_SIGKILL_GRACE_S: float = 5.0

    async def _enforce_cancel_teardown(self) -> None:
        """#593: make the stall auto-cancel decision actually tear down.

        ``cancel_event.set()`` only cancels the run task group; the
        generator unwind can then stall behind the shielded subcountdown or
        an OOM-starved event loop (observed on nsd: 14m52s between
        ``stall_auto_cancel`` and ``handle.cancelled``, a dead-weight
        subprocess occupying the chat slot through an active OOM crisis).
        Poll for natural teardown up to ``_CANCEL_ESCALATION_S``; if the
        subprocess is still alive, kill it directly (descendant-aware,
        SIGTERM → grace → SIGKILL). Shielded so the enclosing scopes'
        cancellation can't strip the safety net; the early-exit poll keeps
        the shield cheap on the normal path (subprocess dies within
        seconds of the cancel).
        """
        pid = self.pid
        if pid is None:
            # Nothing to enforce against — no PID was ever learned (spawn
            # itself hung, or a non-subprocess runner).
            logger.warning(
                "progress_edits.cancel_enforcement_no_pid",
                channel_id=self.channel_id,
            )
            return

        def _alive() -> bool:
            stream = self.stream
            if stream is not None and stream.proc_returncode is not None:
                return False
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            except OSError:
                return True
            return True

        from .utils.subprocess import signal_pid_group

        with anyio.CancelScope(shield=True):
            deadline = time.monotonic() + self._CANCEL_ESCALATION_S
            while time.monotonic() < deadline:
                if not _alive():
                    return
                await anyio.sleep(self._CANCEL_ESCALATION_POLL_S)
            if not _alive():
                return
            logger.warning(
                "progress_edits.cancel_escalated",
                channel_id=self.channel_id,
                pid=pid,
                escalation_s=self._CANCEL_ESCALATION_S,
            )
            signal_pid_group(pid, _signal.SIGTERM)
            grace_deadline = time.monotonic() + self._CANCEL_SIGKILL_GRACE_S
            while time.monotonic() < grace_deadline:
                if not _alive():
                    return
                await anyio.sleep(self._CANCEL_ESCALATION_POLL_S)
            if _alive():
                signal_pid_group(pid, _signal.SIGKILL)

    async def _stall_monitor(self) -> None:
        """Periodically check for event stalls, log diagnostics, and notify.

        Two cadences (#481):
        - **Heartbeat tick** every ``_heartbeat_interval`` (default 30 s):
          updates countdowns, fires closing message, refreshes elapsed
          tail. No stall counters touched.
        - **Stall check** every ``_stall_check_interval`` (default 60 s):
          full diagnostics, threshold selection, suppression matrix,
          notification or auto-cancel.

        The loop sleeps ``min(heartbeat_interval, stall_check_interval)``
        per tick. The stall path runs only when enough wall-clock has
        elapsed since the last stall check, preserving the existing
        ``stall_repeat_seconds`` ≈ 3-tick math the test suite relies on.
        """
        from .utils.proc_diag import (
            collect_proc_diag,
            is_cpu_active,
            is_tree_cpu_active,
        )

        # Initialise pending closing-message slot used by _heartbeat_tick.
        self._pending_closing_message: str | None = None

        while True:
            # #481: tick at the FASTER of the two cadences — heartbeat
            # (30 s default) drives the long-running tail and closing
            # message; stall warnings still gate themselves at wall-clock
            # ``_stall_repeat_seconds`` (180 s default) so faster ticks
            # don't cause warning spam (the gate at line 992-993 below
            # bails out when too soon to repeat). Tests that override
            # ``_stall_check_interval`` to 0.01 s still get fast ticks.
            tick_interval = min(self._heartbeat_interval, self._stall_check_interval)
            await anyio.sleep(tick_interval)

            # Heartbeat tick — cheap (no proc_diag, just dict scans).
            self._heartbeat_tick()
            await self._flush_pending_closing_message()
            # #920: retire a reminder whose request was answered or replaced.
            # Before the live-idle ``continue`` below, so a run-level monitor
            # standing down while live-idle still cleans up.
            try:
                await self._maybe_retire_approval_reminder()
            except Exception:  # noqa: BLE001 - monitor loop must not die
                logger.debug(
                    "progress_edits.approval_reminder_retire_failed", exc_info=True
                )
            # #1711: a live session outlives the run's final by hours. #1779:
            # so does a run the stall it recovered from.
            if self._finalizing or not self._stall_warned:
                await self._retire_stall_notice()
            # #929: then the standalone approval surfaces (retire answered,
            # retry failed sends, re-post due) — fixed order after #920's
            # retire (review amendment 5), also before the live-idle continue.
            try:
                await self._sync_orphan_approvals()
            except Exception:  # noqa: BLE001 - monitor loop must not die
                logger.debug("progress_edits.orphan_sync_failed", exc_info=True)

            # #203: piggy-back a TTL sweep of module-level registries on this
            # periodic tick.  Cheap when idle (empty dicts → early return).
            sweep_stale_registries()
            # #684: before the live-idle ``continue`` below, so it also covers
            # a live session held open by a request nobody can answer.
            self._check_unanswerable_control_requests()
            await self._finish_cli_pending_checks()
            elapsed = self.clock() - self._last_event_at
            # #787: a live session between turns is silent by design (its
            # runner lifecycle owns teardown). Its hold must not read as a
            # stall in ``session.summary peak_idle_seconds``.
            live_idle = self._is_live_session_idle()
            if live_idle:
                # #811: only a gap with no turn open is live-idle time.
                if not self._turn_active:
                    self._peak_live_idle = max(
                        self._peak_live_idle, self._live_idle_gap()
                    )
            else:
                self._peak_idle = max(self._peak_idle, elapsed)
                self._live_idle_logged = False

            # Collect diagnostics on every cycle so we always have a CPU
            # baseline for the next check (fixes cpu_active=None on first
            # stall warning) and can use child/TCP info for threshold
            # selection.
            diag = collect_proc_diag(self.pid) if self.pid else None
            cpu_active = (
                is_cpu_active(self._prev_diag, diag)
                if self._prev_diag and diag
                else None
            )
            tree_active = (
                is_tree_cpu_active(self._prev_diag, diag)
                if self._prev_diag and diag
                else None
            )
            self._prev_diag = diag
            if diag is not None and diag.alive:
                self._last_alive_at = self.clock()

            # Use longer threshold when waiting for user approval, running a
            # tool, or when child processes are active (Agent subagents).
            mcp_server = self._has_running_mcp_tool()
            if self._has_pending_approval():
                # #526 rc20 follow-up: first reminder at 600 s (so users
                # get a visible "no action needed" message in the same
                # window as a normal stall), subsequent reminders gated
                # by the 1800 s refire threshold.
                # #920: a reminder-specific flag, not the shared #526
                # log-pacing clock (a prior rate-limit wait set that one and
                # pushed the first approval reminder out to 30 min).
                if not self._approval_first_reminder_sent:
                    threshold = self._STALL_THRESHOLD_APPROVAL_FIRST
                else:
                    threshold = self._STALL_THRESHOLD_APPROVAL
                threshold_reason = "pending_approval"
                # #1879: what else happens in the run meanwhile (a background
                # agent's steps, say) doesn't answer the request.
                waited = self._oldest_request_wait()
                if waited is not None:
                    elapsed = waited
            elif self._is_rate_limit_waiting():
                # #495/#499/#500: throttled upstream — the run resumes on its
                # own when the retry window elapses. Reuse the approval
                # thresholds; this is an expected wait, not a stall.
                threshold = self._STALL_THRESHOLD_APPROVAL
                threshold_reason = "rate_limit_waiting"
            elif self._is_api_retry_waiting():
                # #792: the CLI is backing off before retrying a failed API
                # call (``system/api_retry``) — same expected-wait handling
                # as a rate-limit window.
                threshold = self._STALL_THRESHOLD_APPROVAL
                threshold_reason = "api_retry_waiting"
            elif self._is_compacting():
                # #819: the CLI is compacting the context (``system/status:
                # compacting``, re-sent every 30 s). Bounded by the engine's
                # latch, so a wedged compaction falls back to the branches
                # below once its heartbeats stop. Sits before
                # ``running_tool``: the open 🗜️ row counts as a running
                # action.
                threshold = self._STALL_THRESHOLD_APPROVAL
                threshold_reason = "compacting"
            elif self._is_background_waiting():
                # #975: agy holds its answer (and prints nothing) until a
                # background task finishes — for as long as agy says so, else
                # up to the engine's own cap (#1831), after which the
                # branches below apply again. Before ``running_tool``: the open background row
                # counts as a running action.
                threshold = self._STALL_THRESHOLD_APPROVAL
                threshold_reason = "background_waiting"
            elif mcp_server is not None:
                threshold = self._STALL_THRESHOLD_MCP_TOOL
                threshold_reason = "running_mcp_tool"
            elif self._children_extend_threshold(diag, tree_active):
                threshold = self._STALL_THRESHOLD_SUBAGENT
                threshold_reason = "active_children"
            elif self._has_running_tool():
                threshold = self._STALL_THRESHOLD_TOOL
                threshold_reason = "running_tool"
            else:
                threshold = self._STALL_THRESHOLD_SECONDS
                threshold_reason = "normal"
            if elapsed < threshold:
                continue

            # #650: a dead subprocess whose run already emitted its final
            # CompletedEvent is a normally-completed run being reaped late,
            # not a stalled one — the detector was racing the post-result
            # subcountdown's 30 s returncode poll and won. Tear the run down
            # through the same cancel machinery, but silently: no WARN and no
            # user-facing "session appears stuck (process_dead)" notice.
            # #614 made user-initiated cancelled-after-delivery the quiet
            # path; this makes the watchdog-initiated variant actually quiet
            # too. Downstream, handle.cancelled_after_delivery keeps the
            # delivered answer untouched.
            if (
                diag is not None
                and diag.alive is False
                and bool(getattr(self.stream, "did_emit_completed", False))
            ):
                # The bridge may still be delivering a follow-up turn's final
                # (a slow Telegram call holds the event loop off the stream).
                # Reaping then cancels that delivery and the turn reads "the
                # session ended before this turn finished" (rc15 integration
                # finding). A bounded delivery ends well inside this grace,
                # after which the stream ends on its own.
                dead_for = (
                    self.clock() - self._last_alive_at
                    if self._last_alive_at is not None
                    else None
                )
                if dead_for is not None and dead_for < self._REAP_DEAD_GRACE_S:
                    continue
                logger.info(
                    "progress_edits.reaped_after_delivery",
                    channel_id=self.channel_id,
                    pid=self.pid,
                    seconds_since_last_event=round(elapsed, 1),
                    last_event_type=(
                        self.stream.last_event_type if self.stream else None
                    ),
                    last_seen_alive_s=(
                        round(self.clock() - self._last_alive_at, 1)
                        if self._last_alive_at is not None
                        else None
                    ),
                    event_seq=self.event_seq,
                )
                if self.cancel_event is not None:
                    self.cancel_event.set()
                await self._enforce_cancel_teardown()
                self.signal_send.close()
                return

            if live_idle and not (diag is not None and diag.alive is False):
                # #787: no stall WARN, no stall_warnings count, no chat
                # warning while live-idle — whatever the child-process or
                # wake-up state. Before #510 the run-level monitor could read
                # another chat's stream here; now it reads its own, and a
                # live hold (pending ScheduleWakeup, background tasks) is by
                # definition not a hang. A dead process still falls through
                # to the process_dead arm below.
                self._frozen_ring_count = 0
                if not self._live_idle_logged:
                    self._live_idle_logged = True
                    self._bump_stall_suppression("live_idle")
                    logger.info(
                        "progress_edits.stall_live_idle_suppressed",
                        channel_id=self.channel_id,
                        seconds_since_last_event=round(self._live_idle_gap(), 1),
                        threshold_reason=threshold_reason,
                        run_level=self.run_level,
                        pid=self.pid,
                        # #929: requests shown on standalone approval messages.
                        orphan_approvals=(
                            self.orphan_approvals.surfaced_count
                            if self.orphan_approvals is not None
                            else 0
                        ),
                    )
                continue

            logger.info(
                "progress_edits.stall_threshold_selected",
                channel_id=self.channel_id,
                threshold=threshold,
                reason=threshold_reason,
                elapsed=round(elapsed, 1),
            )

            now = self.clock()
            # #920: an approval wait repeats every 30 min (as documented),
            # not every ``stall_repeat_seconds`` once past the 30-min mark —
            # elapsed never resets while the request waits. Paced here, not
            # in the send block, so paced ticks don't bump ``stall_warn_count``.
            # #1879: from the last reminder, whatever happened since.
            repeat_s = (
                self._STALL_THRESHOLD_APPROVAL
                if threshold_reason == "pending_approval"
                else self._stall_repeat_seconds
            )
            if self._stall_warned and (now - self._last_stall_warn_at) < repeat_s:
                continue
            if (
                threshold_reason == "pending_approval"
                and self._approval_first_reminder_sent
                and now - self._approval_reminded_at < repeat_s
            ):
                continue

            self._stall_warned = True
            self._stall_warn_count += 1
            self._last_stall_warn_at = now
            # #495: ``_total_stall_warn_count`` is the number reported as
            # ``stall_warnings`` in ``session.summary`` and consumed by
            # /monitor. It used to be incremented here — upstream of both the
            # WARN/INFO demotion fork and the whole expected-wait suppression
            # matrix — so a 5 h plan-approval wait reported stall_warnings=88
            # even though not one of those ticks was a genuine stall. It is
            # now incremented only where a stall WARNING is actually emitted
            # (see ``_count_stall_warning``), so the metric means what its
            # name says.

            # #470/#481: compute the 5 expected-wait booleans once. Used to
            # gate BOTH the auto-cancel arm (below) and the notification
            # branches (further down — those add a ``not frozen_escalate``
            # master gate so genuinely-frozen sessions still warn). Auto-
            # cancel is gated unconditionally — a session that's about to
            # gracefully close (#470 watchdog) or legitimately waiting on
            # a pending timer (#481) must not be killed.
            _post_result_idle = self._is_post_result_idle()
            _wakeup_state = self._has_pending_wakeup()
            _monitor_state = self._has_active_monitor()
            _bash_grace = self._has_recent_bash_action(self._bash_grace_seconds)
            _bash_fresh = self._has_fresh_bash_output(threshold / 2.0)
            # #333 Tier 2 (defense-in-depth): post-result idle alone is no
            # longer enough to suppress auto-cancel indefinitely. The
            # claude.py watchdog (Tier 1) should close the subprocess
            # within ``post_result_idle_timeout + grace`` (≈ 660 s). If
            # we're still in post-result idle past the limbo threshold
            # AND no other expected-wait flag is set, treat as limbo and
            # let auto-cancel fire. Older expected-wait suppression is
            # preserved for the legitimate case (e.g. ScheduleWakeup, an
            # active Monitor, or a long bash polling loop).
            _post_result_age = self._post_result_idle_age_seconds()
            _post_result_limbo = (
                _post_result_idle
                and not self._is_live_session_idle()
                and _post_result_age is not None
                and _post_result_age > self._POST_RESULT_LIMBO_THRESHOLD_S
            )
            _real_pending = (
                _wakeup_state is not None
                or _monitor_state is not None
                or _bash_grace
                or _bash_fresh
            )
            # #495/#499/#500: an unanswered approval and an upstream rate-limit
            # retry window are expected waits too. They were previously absent
            # from this set, so a plan-approval wait could reach the auto-cancel
            # arm as well as emitting spurious WARNs.
            _expected_wait_reason = threshold_reason in (
                "pending_approval",
                "rate_limit_waiting",
                "api_retry_waiting",
                "compacting",
                "background_waiting",
            )
            _expected_wait = (
                (_post_result_idle and not _post_result_limbo)
                or _real_pending
                or _expected_wait_reason
            )

            # #333 Tier 2: one-shot warning when limbo is detected. This
            # complements the claude.py watchdog's ``runner.limbo_detected``
            # event from the runner side — both signals get picked up by
            # ``untether-issue-watcher`` and indicate Tier 1 missed an
            # edge case (subprocess wouldn't die to SIGTERM/SIGKILL, or
            # the watchdog itself never ran).
            if _post_result_limbo and not self._post_result_limbo_logged:
                self._post_result_limbo_logged = True
                logger.warning(
                    "progress_edits.post_result_limbo_detected",
                    channel_id=self.channel_id,
                    pid=self.pid,
                    post_result_age_s=round(_post_result_age or 0.0, 1),
                    limbo_threshold_s=self._POST_RESULT_LIMBO_THRESHOLD_S,
                    stall_warn_count=self._stall_warn_count,
                )

            last_action = self._last_action_summary()

            recent = list(self.stream.recent_events) if self.stream else []
            stderr_hint = (
                self.stream.stderr_capture[-3:]
                if self.stream and self.stream.stderr_capture
                else None
            )

            # #526: when the stall is the user reading the plan /
            # deliberating on an approval, demote the WARN to a different
            # structured INFO (``subprocess.approval_pending``) and pace it
            # to once per 30 minutes. The chat-side rendering below still
            # emits the friendly "⏳ Waiting for your … (N min)" copy
            # (#494-C, #919) — operators just stop getting warn-filter spam for
            # what is by definition not a hang. The daemon
            # (``untether-issue-watcher``) and ``/monitor`` are configured
            # to treat WARNs as auto-fileable, so this also stops
            # spurious GitHub issue creation (closes #533).
            # #495/#499/#500: ``rate_limit_waiting`` joins ``pending_approval``
            # as a demoted reason — an upstream throttle resumes by itself, so
            # it is by definition not a hang either.
            if threshold_reason in (
                "pending_approval",
                "rate_limit_waiting",
                "api_retry_waiting",
                "compacting",
                "background_waiting",
            ):
                if (
                    self._last_approval_pending_emit_at == 0.0
                    or now - self._last_approval_pending_emit_at
                    >= _APPROVAL_PENDING_REFIRE_S
                ):
                    self._last_approval_pending_emit_at = now
                    logger.info(
                        "subprocess.approval_pending",
                        channel_id=self.channel_id,
                        engine=getattr(self.tracker, "engine", None),
                        pid=self.pid,
                        seconds_since_last_event=round(now - self._last_event_at, 1),
                        last_action=last_action,
                        recent_events=[(round(t, 1), lbl) for t, lbl in recent[-3:]],
                        approval_pending=True,
                        reason=threshold_reason,
                        source="bridge",
                    )
            else:
                self._count_stall_warning()
                logger.warning(
                    "progress_edits.stall_detected",
                    channel_id=self.channel_id,
                    seconds_since_last_event=round(elapsed, 1),
                    last_event_seq=self.event_seq,
                    stall_warn_count=self._stall_warn_count,
                    pid=self.pid,
                    last_action=last_action,
                    last_event_type=(
                        self.stream.last_event_type if self.stream else None
                    ),
                    process_alive=diag.alive if diag else None,
                    process_state=diag.state if diag else None,
                    tcp_established=diag.tcp_established if diag else None,
                    tcp_total=diag.tcp_total if diag else None,
                    rss_kb=diag.rss_kb if diag else None,
                    fd_count=diag.fd_count if diag else None,
                    cpu_active=cpu_active,
                    tree_active=tree_active,
                    last_seen_alive_s=(
                        round(now - self._last_alive_at, 1)
                        if self._last_alive_at is not None
                        else None
                    ),
                    recent_events=[(round(t, 1), lbl) for t, lbl in recent[-5:]],
                    stderr_hint=stderr_hint,
                    approval_pending=False,
                )

            # Auto-cancel: dead process, no-PID zombie, or absolute cap.
            # #470/#481: when an expected-wait state is active, skip the
            # ``max_warnings`` arm — auto-cancel was designed for "the
            # subprocess is stuck", not for "the watchdog is doing its job"
            # (post-result idle) or "we're waiting on a legitimate timer"
            # (ScheduleWakeup/Monitor/Bash polling). The ``process_dead``
            # and ``no_pid_no_events`` arms still fire — those mean the
            # subprocess actually crashed/never started, which is fatal
            # regardless of the wait state.
            auto_cancel_reason: str | None = None
            if diag and diag.alive is False:
                auto_cancel_reason = "process_dead"
            elif (
                self.pid is None
                and self.engine_event_count == 0
                and self._stall_warn_count >= self._STALL_MAX_WARNINGS_NO_PID
            ):
                auto_cancel_reason = "no_pid_no_events"
            elif _expected_wait:
                # Don't auto-cancel during expected waits even if
                # warn_count has accumulated. Each new tick will re-check
                # whether the wait state still holds; once Claude resumes
                # emitting events, _stall_warned resets via _last_event_at
                # and the warn_count effectively rolls back.
                self._bump_stall_suppression("expected_wait")
                logger.info(
                    "progress_edits.stall_auto_cancel_suppressed_expected_wait",
                    channel_id=self.channel_id,
                    stall_warn_count=self._stall_warn_count,
                    pid=self.pid,
                    post_result=_post_result_idle,
                    pending_wakeup=_wakeup_state is not None,
                    active_monitor=_monitor_state is not None,
                    bash_grace=_bash_grace,
                    bash_fresh=_bash_fresh,
                )
            elif self._stall_warn_count >= self._STALL_MAX_WARNINGS:
                # Suppress auto-cancel when process is actively working
                # (CPU ticks incrementing between diagnostic snapshots).
                # Extended thinking phases produce no JSONL events but the
                # process is alive and busy — killing it is a false positive.
                #
                # tree_active covers the case where the main process is
                # sleeping but child processes (subagents, tool subprocesses)
                # are burning CPU. Without this branch, long subagent runs are
                # killed after MAX_WARNINGS even though the child tree is
                # making progress (#309 CodeRabbit feedback).
                if cpu_active is True:
                    logger.info(
                        "progress_edits.stall_suppressed_by_activity",
                        channel_id=self.channel_id,
                        stall_warn_count=self._stall_warn_count,
                        pid=self.pid,
                    )
                elif tree_active is True and self._has_active_children(diag):
                    logger.info(
                        "progress_edits.stall_suppressed_by_tree_activity",
                        channel_id=self.channel_id,
                        stall_warn_count=self._stall_warn_count,
                        pid=self.pid,
                        child_pids=diag.child_pids if diag else [],
                    )
                else:
                    auto_cancel_reason = "max_warnings"

            if auto_cancel_reason is not None:
                logger.warning(
                    "progress_edits.stall_auto_cancel",
                    channel_id=self.channel_id,
                    reason=auto_cancel_reason,
                    stall_warn_count=self._stall_warn_count,
                    pid=self.pid,
                    event_seq=self.event_seq,
                    engine_events=self.engine_event_count,
                    last_event_type=(
                        self.stream.last_event_type if self.stream else None
                    ),
                    last_seen_alive_s=(
                        round(now - self._last_alive_at, 1)
                        if self._last_alive_at is not None
                        else None
                    ),
                )
                if self.cancel_event is not None:
                    self.cancel_event.set()
                try:
                    await self.transport.send(
                        channel_id=self.channel_id,
                        message=RenderedMessage(text=_AUTO_CANCEL_NOTICE),
                        options=SendOptions(thread_id=self.thread_id),
                    )
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "progress_edits.stall_auto_cancel_notify_failed", exc_info=True
                    )
                # #593: enforcement — the cancel DECISION must end in actual
                # teardown. cancel_event only cancels the run task group;
                # the generator unwind can stall behind a shielded
                # subcountdown or an OOM-starved event loop (observed:
                # 14m52s between stall_auto_cancel and handle.cancelled on
                # nsd). If the subprocess is still alive after the
                # escalation window, kill it directly (descendant-aware).
                await self._enforce_cancel_teardown()
                # Close signal stream so _run_loop exits
                self.signal_send.close()
                return

            # Track whether the recent_events ring buffer has changed since
            # last stall check.  A frozen buffer means no new JSONL events
            # arrived — the process may be stuck in a retry loop despite
            # burning CPU.
            recent_snapshot = [(round(t, 1), lbl) for t, lbl in recent[-5:]]
            if self._prev_recent_events == recent_snapshot:
                self._frozen_ring_count += 1
            else:
                self._frozen_ring_count = 0
            self._prev_recent_events = recent_snapshot

            # #500: a frozen ring buffer is only evidence of a hang when the
            # session is *supposed* to be producing events. While Claude is
            # blocked on an unanswered control_request (or inside a rate-limit
            # retry window) no JSONL arrives BY DEFINITION, so the counter
            # climbed monotonically — observed at 12 and then 85 on a 5 h plan
            # approval — and ``frozen_escalate`` went permanently True. Since
            # every expected-wait suppressor below is gated on
            # ``not frozen_escalate``, an approval wait bypassed all of them
            # and emitted progress_edits.frozen_ring_escalation regardless.
            #
            # Hold the counter at zero for the duration of the expected wait
            # rather than merely skipping the escalation: otherwise the moment
            # the user finally clicks Approve, a counter of 85 would trip an
            # immediate false escalation on the very next tick.
            if _expected_wait_reason or self._is_live_session_idle():
                # #776: a live session between turns is silent by design —
                # its runner lifecycle, not the stall detector, ends it.
                self._frozen_ring_count = 0

            # Suppress Telegram notification when process is CPU-active
            # (extended thinking, background agents). Instead, trigger a
            # heartbeat re-render so the elapsed time counter keeps ticking.
            #
            # Exception 1: if the ring buffer has been frozen for 3+ checks,
            # the process is likely stuck (retry loop, hung API call, dead
            # thinking) — escalate to a notification despite CPU activity.
            # Exception 2: if the main process is sleeping (state=S), CPU
            # activity is from child processes (hung Bash tool, stuck curl),
            # not from Claude doing extended thinking — notify the user.
            _FROZEN_ESCALATION_THRESHOLD = 3
            frozen_escalate = self._frozen_ring_count >= _FROZEN_ESCALATION_THRESHOLD
            main_sleeping = diag is not None and diag.state == "S"
            _tool_running = self._has_running_tool() or mcp_server is not None

            # Stuck-after-tool_result detector (#322) runs BEFORE the generic
            # notification branches so its specific message + recovery path
            # wins when the pattern matches. Tier 1 logs, Tier 2 SIGTERMs MCP
            # adapters, Tier 3 cancels. Non-matching cases fall through to
            # the existing generic handling.
            if self._detect_stuck_after_tool_result(cpu_active=cpu_active):
                result = await self._handle_stuck_after_tool_result(
                    diag=diag,
                    mcp_server=mcp_server,
                    last_action=last_action,
                )
                if result == "cancelled":
                    # Tier 3: signal_send closed, run_loop will exit
                    return
                # Tier 1/2: suppress generic notification this tick, bump the
                # render loop so the user sees the "hung" message render with
                # updated elapsed time, then continue to next stall check.
                self.event_seq += 1
                with contextlib.suppress(
                    anyio.WouldBlock,
                    anyio.BrokenResourceError,
                    anyio.ClosedResourceError,
                ):
                    self.signal_send.send_nowait(None)
                continue

            # #470/#481: expected-wait suppression matrix. Gated by
            # ``not frozen_escalate`` — a genuinely-frozen session
            # (no JSONL events for 3+ stall ticks AND CPU still active)
            # falls through to the existing notification path so the
            # user gets a real warning. Each branch logs its own info
            # event so journalctl can audit which rule fired. The
            # heartbeat bump keeps the elapsed-time tail current
            # without resetting stall counters.
            # #920 (live R20-920e): an approval wait is not a stall — its
            # reminder must not be swallowed by the activity suppressions
            # below. The open AskUserQuestion / tool row counts as a running
            # tool and MCP children keep CPU busy while the main process
            # sleeps, which silenced every reminder after the first.
            _approval_wait = threshold_reason == "pending_approval"
            # #975: the ⏳ line for a background wait is information, not a
            # stall warning — the open command row and its busy child would
            # otherwise swallow it the same way.
            _background_wait = threshold_reason == "background_waiting"
            _notify_anyway = frozen_escalate or _approval_wait or _background_wait
            if not _notify_anyway and _post_result_idle:
                self._bump_stall_suppression("post_result")
                logger.info(
                    "progress_edits.stall_post_result_suppressed",
                    channel_id=self.channel_id,
                    seconds_since_last_event=round(elapsed, 1),
                    stall_warn_count=self._stall_warn_count,
                    pid=self.pid,
                )
                self._bump_heartbeat()
            elif not _notify_anyway and _wakeup_state is not None:
                soonest, count = _wakeup_state
                logger.info(
                    "progress_edits.stall_schedule_wakeup_suppressed",
                    channel_id=self.channel_id,
                    seconds_since_last_event=round(elapsed, 1),
                    stall_warn_count=self._stall_warn_count,
                    pid=self.pid,
                    soonest_remaining_s=round(soonest, 1),
                    wakeup_count=count,
                )
                self._bump_heartbeat()
            elif not _notify_anyway and _monitor_state is not None:
                soonest, count = _monitor_state
                logger.info(
                    "progress_edits.stall_monitor_active_suppressed",
                    channel_id=self.channel_id,
                    seconds_since_last_event=round(elapsed, 1),
                    stall_warn_count=self._stall_warn_count,
                    pid=self.pid,
                    soonest_remaining_s=round(soonest, 1),
                    monitor_count=count,
                )
                self._bump_heartbeat()
            elif not _notify_anyway and _bash_grace:
                logger.info(
                    "progress_edits.stall_bash_grace_suppressed",
                    channel_id=self.channel_id,
                    seconds_since_last_event=round(elapsed, 1),
                    stall_warn_count=self._stall_warn_count,
                    pid=self.pid,
                    bash_grace_seconds=self._bash_grace_seconds,
                )
                self._bump_heartbeat()
            elif not _notify_anyway and _bash_fresh:
                logger.info(
                    "progress_edits.stall_long_bash_suppressed",
                    channel_id=self.channel_id,
                    seconds_since_last_event=round(elapsed, 1),
                    stall_warn_count=self._stall_warn_count,
                    pid=self.pid,
                    freshness_threshold_s=round(threshold / 2.0, 1),
                )
                self._bump_heartbeat()
            elif cpu_active is True and not _notify_anyway and not main_sleeping:
                logger.info(
                    "progress_edits.stall_suppressed_notification",
                    channel_id=self.channel_id,
                    seconds_since_last_event=round(elapsed, 1),
                    stall_warn_count=self._stall_warn_count,
                    pid=self.pid,
                    frozen_ring_count=self._frozen_ring_count,
                )
                # Heartbeat: bump event_seq to wake the render loop and
                # refresh the progress message with updated elapsed time.
                # Does NOT reset _last_event_at or stall counters.
                self.event_seq += 1
                with contextlib.suppress(
                    anyio.WouldBlock,
                    anyio.BrokenResourceError,
                    anyio.ClosedResourceError,
                ):
                    self.signal_send.send_nowait(None)
            elif (
                cpu_active is True
                and main_sleeping
                and _tool_running
                and self._stall_warn_count > 1
                and not _approval_wait
            ):
                # Tool subprocess actively working — first warning already
                # sent, suppress repeats until CPU goes idle.  The ring
                # buffer being "frozen" is expected when a tool runs (no
                # JSONL events while waiting for a child process), so we
                # intentionally do NOT check frozen_escalate here.
                # Keeps #168 fix (first warning fires for sleeping+child
                # scenarios) while eliminating spam for legitimately
                # long-running commands.
                logger.info(
                    "progress_edits.stall_tool_active_suppressed",
                    channel_id=self.channel_id,
                    seconds_since_last_event=round(elapsed, 1),
                    stall_warn_count=self._stall_warn_count,
                    pid=self.pid,
                )
                self.event_seq += 1
                with contextlib.suppress(
                    anyio.WouldBlock,
                    anyio.BrokenResourceError,
                    anyio.ClosedResourceError,
                ):
                    self.signal_send.send_nowait(None)
            elif (
                tree_active is True
                and main_sleeping
                and self._has_active_children(diag)
                and self._stall_warn_count > 1
                and not _approval_wait
            ):
                # Subagent child processes actively working — first warning
                # already sent, suppress repeats.  Similar to tool-active
                # suppression but triggered by tree CPU (child processes)
                # instead of tracked tool state.
                self._bump_stall_suppression("children_active")
                logger.info(
                    "progress_edits.stall_children_active_suppressed",
                    channel_id=self.channel_id,
                    seconds_since_last_event=round(elapsed, 1),
                    stall_warn_count=self._stall_warn_count,
                    pid=self.pid,
                    child_pids=diag.child_pids if diag else [],
                    tcp_total=diag.tcp_total if diag else 0,
                )
                self.event_seq += 1
                with contextlib.suppress(
                    anyio.WouldBlock,
                    anyio.BrokenResourceError,
                    anyio.ClosedResourceError,
                ):
                    self.signal_send.send_nowait(None)
            else:
                # Telegram notification (cpu_active=False/None, or frozen
                # ring buffer escalation despite CPU activity)
                mins = int(elapsed // 60)
                mcp_hung = mcp_server is not None and frozen_escalate
                # Initialised here (not inside the final else) so the
                # _genuinely_stuck predicate below can reference it safely
                # from every branch.
                _tool_name: str | None = None
                # #919/#920: set by the pending_approval branch below.
                _approval_info: _PendingRequestInfo | None = None
                _is_approval_reminder = False
                _current = self._current_action()
                _action_running = _current is not None and not _current.completed
                n_children = 0
                # #1779: a running shell command is named, not counted.
                if threshold_reason == "active_children" and not (
                    _action_running and (last_action or "").startswith("command:")
                ):
                    n_children = await self._working_child_count(diag)
                if mcp_hung:
                    self._count_stall_warning()
                    logger.warning(
                        "progress_edits.mcp_tool_hung",
                        channel_id=self.channel_id,
                        mcp_server=mcp_server,
                        frozen_ring_count=self._frozen_ring_count,
                        seconds_since_last_event=round(elapsed, 1),
                        pid=self.pid,
                    )
                    parts = [
                        f"⏳ MCP tool may be hung: {mcp_server} ({mins} min, no new events)"
                    ]
                elif frozen_escalate:
                    self._count_stall_warning()
                    logger.warning(
                        "progress_edits.frozen_ring_escalation",
                        channel_id=self.channel_id,
                        frozen_ring_count=self._frozen_ring_count,
                        seconds_since_last_event=round(elapsed, 1),
                        pid=self.pid,
                    )
                    # When a known tool is running and main process is sleeping
                    # (waiting for child), use reassuring message instead of
                    # alarming "No progress" — the tool subprocess is working.
                    _frozen_tool = None
                    if last_action:
                        for _pfx in ("tool:", "note:", "command:"):
                            if last_action.startswith(_pfx):
                                _rest = last_action[len(_pfx) :]
                                _frozen_tool = (
                                    "Bash"
                                    if _pfx == "command:"
                                    else _rest.split(" ", 1)[0].split(":", 1)[0]
                                )
                                break
                    if _frozen_tool and main_sleeping and cpu_active is True:
                        parts = [
                            f"⏳ {_frozen_tool} command still running ({mins} min)"
                        ]
                    else:
                        parts = [
                            f"⏳ No progress for {mins} min (CPU active, no new events)"
                        ]
                elif threshold_reason == "pending_approval":
                    # #494-C: user is waiting on an approval button; the stall
                    # warning is expected, not a sign the agent has frozen.
                    # Distinguish from genuine "no progress" copy so the user
                    # realises the buttons above are theirs to action.
                    # #526 rc20 follow-up: nsd evidence (2026-05-18) showed
                    # users cancelling at ~13 min because the original copy
                    # didn't make the "tap a button" affordance explicit
                    # enough — they assumed the session had hung.
                    # #919: say what is pending (an answer, a plan approval
                    # or a named tool's approval) instead of "approval" for
                    # everything; no ``Last:`` line (it only repeated the
                    # request, in its internal log form).
                    _approval_info = self._pending_request_info()
                    _is_approval_reminder = True
                    # #1879: due by the oldest request, but about this one.
                    named = self._request_age(_approval_info)
                    if named is not None:
                        mins = int(named // 60)
                    parts = [
                        _approval_reminder_headline(
                            _approval_info, mins, self._request_wait_s(_approval_info)
                        )
                    ]
                    if (
                        _approval_info is not None
                        and _approval_info.kind == "question"
                        and _approval_info.question
                    ):
                        parts.append(f"❓ {_approval_info.question}")
                elif _background_wait:
                    n_bg = self._background_wait_count()
                    parts = [
                        f"⏳ Antigravity is waiting for {n_bg} background"
                        f" task{'' if n_bg == 1 else 's'} ({mins} min) — agy"
                        " holds its answer until they finish."
                    ]
                elif (
                    diag is not None
                    and diag.alive
                    and diag.state in _STOPPED_PROC_STATES | _BLOCKED_PROC_STATES
                ):
                    # #953: say what the engine process itself is doing.
                    # #1439: the process state letter goes to the logs only.
                    if diag.state in _STOPPED_PROC_STATES:
                        parts = [
                            f"⏳ Engine process is stopped ({mins} min) \N{EM DASH}"
                            " something on the host paused it"
                        ]
                    else:
                        parts = [
                            f"⏳ Engine process is waiting on disk or network"
                            f" ({mins} min)"
                        ]
                elif mcp_server is not None:
                    parts = [f"⏳ MCP tool running: {mcp_server} ({mins} min)"]
                elif n_children:
                    if tree_active is True:
                        parts = [
                            f"⏳ Waiting for child processes ({n_children} children, {mins} min)"
                        ]
                    else:
                        parts = [
                            f"⏳ Child processes idle ({n_children} children, {mins} min)"
                        ]
                else:
                    # Extract tool name from last running action for
                    # actionable stall messages ("Bash command still running"
                    # instead of generic "session may be stuck").
                    if last_action and (
                        _action_running or threshold_reason != "active_children"
                    ):
                        for _prefix in ("tool:", "note:", "command:"):
                            if last_action.startswith(_prefix):
                                _rest = last_action[len(_prefix) :]
                                _raw = _rest.split(" ", 1)[0].split(":", 1)[0]
                                # Map kind prefix to user-friendly name
                                _tool_name = "Bash" if _prefix == "command:" else _raw
                                break
                    if _tool_name and main_sleeping:
                        if cpu_active is True or tree_active is True:
                            parts = [
                                f"⏳ {_tool_name} command still running ({mins} min)"
                            ]
                        else:
                            parts = [
                                f"⏳ {_tool_name} tool may be stuck ({mins} min, no CPU activity)"
                            ]
                    elif cpu_active is True:
                        parts = [f"⏳ Still working ({mins} min, CPU active)"]
                    else:
                        parts = [f"⏳ No progress for {mins} min"]
                # #919: an approval wait is expected, so no alarm-style
                # repeat counter on its reminder.
                if (
                    self._stall_warn_count > 1
                    and threshold_reason != "pending_approval"
                    and not _background_wait
                ):
                    parts[0] += f" (warned {self._stall_warn_count}x)"
                # "session may be stuck" — only when genuinely stuck
                # (no tool identified, cpu not active, not MCP/frozen,
                # not waiting on a user approval button — #494-C)
                _genuinely_stuck = (
                    not mcp_hung
                    and not frozen_escalate
                    and mcp_server is None
                    and threshold_reason != "active_children"
                    and threshold_reason != "pending_approval"
                    and not _background_wait
                    and not (_tool_name and main_sleeping)
                    and cpu_active is not True
                )
                if _genuinely_stuck:
                    parts.append("— session may be stuck.")
                # #919: plain action title for the chat; the raw
                # ``kind:title (status)`` form stays in the log fields.
                if threshold_reason != "pending_approval" and (
                    _disp := self._last_action_display()
                ):
                    parts.append(f"Last: {_disp}")
                parts.append("/cancel to stop.")
                text = "\n".join(parts)
                if _is_approval_reminder:
                    await self._send_approval_reminder(text, _approval_info, mins)
                    continue
                try:
                    ref = await self.transport.send(
                        channel_id=self.channel_id,
                        message=RenderedMessage(text=text),
                        options=SendOptions(
                            thread_id=self.thread_id,
                            replace=self._stall_notice_ref,
                        ),
                    )
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "progress_edits.stall_notify_failed",
                        exc_info=True,
                    )
                else:
                    self._stall_notice_ref = ref or self._stall_notice_ref

    def _bump_heartbeat(self) -> None:
        """Wake the render loop without changing stall counters or last_event_at.

        Used by both existing CPU-active suppression branches (lines 1148-,
        1179-, 1205-) and the new #481 suppression matrix. Idempotent —
        the signal channel is buffer=1; subsequent send_nowait calls hit
        WouldBlock harmlessly because the loop only re-renders if
        rendered_seq != event_seq.
        """
        self.event_seq += 1
        with contextlib.suppress(
            anyio.WouldBlock,
            anyio.BrokenResourceError,
            anyio.ClosedResourceError,
        ):
            self.signal_send.send_nowait(None)

    def _bump_stall_suppression(self, reason: str) -> None:
        """#333 Task 4b: count a suppression event for ``session.summary``.

        ``reason`` is a stable kebab-case label (e.g. ``"post_result"``,
        ``"children_active"``, ``"expected_wait"``). Stored on the
        stream's ``stall_suppression_counts`` dict so the summary line
        in ``session.summary`` (emitted from ``run_runner_with_cancel``)
        can render ``stall_suppressions=expected_wait:N,post_result:N``.
        """
        if self.stream is None:
            return
        counts = getattr(self.stream, "stall_suppression_counts", None)
        if counts is None:
            return
        counts[reason] = counts.get(reason, 0) + 1

    def _is_post_result_idle(self) -> bool:
        """#470: suppression — Claude session is past its `result` event.

        Returns True when ``stream.last_event_type == "result"`` AND
        ``engine_state.result_received_at`` is armed (i.e. the post-result
        idle watchdog is the legitimate owner of the silence). The
        bidirectional CLI keeps stdin open between turns; the watchdog
        will close it after ``post_result_idle_timeout``. Stall warnings
        during that window are pure noise — and the auto-cancel arm would
        otherwise wrongly kill a session that's about to gracefully close.

        Stays engine-agnostic via getattr — engines without engine_state
        no-op gracefully.
        """
        stream = self.stream
        if stream is None:
            return False
        engine_state = getattr(stream, "engine_state", None)
        if self._is_live_session_idle():
            # #776: a live Claude session between turns emits task /
            # command_lifecycle lines while idle, so last_event_type is not a
            # reliable "past the result" signal — the turn state is.
            return True
        if getattr(stream, "last_event_type", None) != "result":
            return False
        if engine_state is None:
            return False
        return getattr(engine_state, "result_received_at", None) is not None

    def note_turn_boundary(self, phase: str) -> None:
        """#811: a live-session follow-up / wake turn opened or closed.

        Metric-only: feeds ``peak_live_idle_seconds``. Stall suppression is
        unchanged — run-level edits keep standing down during turns."""
        if phase == "started":
            self._turn_active = True
        elif phase == "completed":
            self._turn_active = False
            self._live_idle_baseline = self.clock()

    def _live_idle_gap(self) -> float:
        """#811: seconds since the later of the last run event and the last
        live-session turn's completion."""
        since = self._last_event_at
        if self._live_idle_baseline is not None:
            since = max(since, self._live_idle_baseline)
        return self.clock() - since

    def _is_live_session_idle(self) -> bool:
        """#776: a live session sitting between turns (the runner's
        live-session lifecycle owns its teardown, so it is never limbo)."""
        stream = self.stream
        engine_state = getattr(stream, "engine_state", None) if stream else None
        if engine_state is None or not getattr(engine_state, "live_mode", False):
            return False
        if not getattr(engine_state, "completed_turns", 0):
            return False
        if self.run_level:
            # The run's own progress monitor stands down after the run's
            # result: each follow-up turn has its own ProgressEdits watching
            # it, and this one no longer receives the turn's events (review
            # finding — it would warn/auto-cancel a healthy wake turn).
            return True
        return not getattr(engine_state, "turn_open", True)

    def _post_result_idle_age_seconds(self) -> float | None:
        """#333 Tier 2: seconds since ``result_received_at`` was armed.

        Returns None if not in post-result idle state. Used by the stall
        detector to detect limbo — when the watchdog's post-result
        countdown should have closed the subprocess but didn't.

        Uses ``self.clock()`` (matches the bridge's clock injection) — in
        production this is ``time.monotonic`` which is what claude.py uses
        to set ``result_received_at``; in tests it's the fake clock so
        ages line up with whatever the test driver advances.
        """
        stream = self.stream
        if stream is None:
            return None
        engine_state = getattr(stream, "engine_state", None)
        if engine_state is None:
            return None
        armed_at = getattr(engine_state, "result_received_at", None)
        if armed_at is None:
            return None
        return self.clock() - armed_at

    def _has_pending_wakeup(self) -> tuple[float, int] | None:
        """#481: suppression — ScheduleWakeup with future deadline.

        Returns (soonest_remaining_seconds, count) when at least one entry
        in ``engine_state.live_wakeups`` has a deadline still in the future
        (or 0.0, which means the deadline is unknown but the wakeup is
        armed — still a legitimate wait). Returns None otherwise.

        ScheduleWakeup parks the Claude subprocess waiting for an upstream
        timer fire (#289); during that wait Untether sees no JSONL events
        but the silence is expected. This suppression only fires the
        Telegram notification — the structlog WARN at line 1000 still
        emits, so untether-issue-watcher and ops dashboards stay informed.
        """
        stream = self.stream
        if stream is None:
            return None
        engine_state = getattr(stream, "engine_state", None)
        if engine_state is None:
            return None
        live = getattr(engine_state, "live_wakeups", None)
        if not live:
            return None
        now = self.clock()
        soonest: float | None = None
        for deadline in live.values():
            # 0.0 = unknown deadline (legacy delay_ms fallback path or
            # malformed input); treat as still-armed so we don't suppress
            # the warning forever.
            if deadline == 0.0:
                soonest = 0.0
                continue
            remaining = deadline - now
            if remaining <= 0:
                continue
            if soonest is None or remaining < soonest:
                soonest = remaining
        if soonest is None:
            return None
        return (soonest, len(live))

    def _has_active_monitor(self) -> tuple[float, int] | None:
        """#481: suppression — Monitor handle with future deadline.

        Mirrors ``_has_pending_wakeup`` for ``engine_state.live_monitors``.
        Monitor primitives park the subprocess on a child-process or
        external-event watcher; legitimate silence until the deadline.
        """
        stream = self.stream
        if stream is None:
            return None
        engine_state = getattr(stream, "engine_state", None)
        if engine_state is None:
            return None
        live = getattr(engine_state, "live_monitors", None)
        if not live:
            return None
        now = self.clock()
        soonest: float | None = None
        for deadline in live.values():
            if deadline == 0.0:
                soonest = 0.0
                continue
            remaining = deadline - now
            if remaining <= 0:
                continue
            if soonest is None or remaining < soonest:
                soonest = remaining
        if soonest is None:
            return None
        return (soonest, len(live))

    def _last_action_age(self) -> tuple[str | None, float | None]:
        """Return (tool_name, age_seconds) for the most-recent open action.

        Walks ``tracker._actions`` newest-first (insertion order in the
        dict; the tracker doesn't reorder). Returns (None, None) when no
        open action exists or when ``started_at`` is unset (legacy paths
        without a clock).
        """
        for action_state in reversed(list(self.tracker._actions.values())):
            if action_state.completed:
                return (None, None)
            name = action_state.action.detail.get("name") or action_state.action.title
            tool_name = name if isinstance(name, str) else None
            started_at = action_state.started_at
            if started_at == 0.0:
                return (tool_name, None)
            return (tool_name, self.clock() - started_at)
        return (None, None)

    def _has_recent_bash_action(self, grace_s: float) -> bool:
        """#481: suppression — Bash/BashOutput/KillShell within grace window.

        Returns True when the most recent open action is a Bash-family
        tool and its age is less than ``grace_s``. Covers the "command
        is in its startup phase / first poll cycle" window where the
        chat-side stall warning would be premature.
        """
        tool_name, age = self._last_action_age()
        if tool_name is None or age is None:
            return False
        if tool_name not in ("Bash", "BashOutput", "KillShell"):
            return False
        return age < grace_s

    def _has_fresh_bash_output(self, freshness_s: float) -> bool:
        """#481: suppression — recent BashOutput tool_use within freshness_s.

        BashOutput is Claude Code's mechanism for polling backgrounded
        Bash shells; each call is a fresh tool_use+tool_result cycle. The
        most-recent BashOutput's last_update_at signals "Claude got new
        stdout from this bash recently", which IS the upstream proxy for
        "the command isn't actually frozen". Returns True when any open
        or recently-completed BashOutput action has last_update_at within
        the freshness window.
        """
        now = self.clock()
        for action_state in self.tracker._actions.values():
            name = action_state.action.detail.get("name") or action_state.action.title
            if name != "BashOutput":
                continue
            if action_state.last_update_at == 0.0:
                continue
            if (now - action_state.last_update_at) < freshness_s:
                return True
        return False

    def _check_unanswerable_control_requests(self) -> None:
        """#684: WARN once per request that has waited past ``tool_timeout``
        with nothing that can answer it — no approval/option button on any
        live message of the run and no text-reply route (``no_keyboard``), or
        no stdin writer for the session (``no_session_writer``).

        Never auto-denies and leaves the registry and the live-session hold
        untouched (decisions D3/D4). #929: before the WARN, a request waiting
        past ``_ORPHAN_RESCUE_GRACE_S`` with no button visible anywhere (other
        than other standalone surfaces) is *rescued* — queued on the run's
        standalone approval surface, sent on the next tick. The kill switch
        ``detect_unanswerable_control_requests`` disables both. Run-level
        only: this monitor lives for the whole run (pre-result, follow-up
        turns, live idle) and reads the run's own stream (#510).
        """
        if not (self.run_level and self._detect_unanswerable):
            return
        try:
            es = getattr(self.stream, "engine_state", None) if self.stream else None
            probe = getattr(es, "control_request_snapshot", None)
            if not callable(probe):
                return
            all_snaps = list(probe())
            if not all_snaps:
                return
            surface = self.control_surface_probe
            visible = surface() if surface is not None else None
            orphans = self.orphan_approvals
            if orphans is not None and visible is not None:
                # Other surfaces' buttons answer only their own request.
                others = visible - orphans.callbacks()
                if not others:
                    owned = orphans.request_ids()
                    for snap in all_snaps:
                        if (
                            snap.age_s >= self._ORPHAN_RESCUE_GRACE_S
                            and snap.writer_ok
                            and not snap.answerable_by_text
                            and snap.request_id not in owned
                        ):
                            orphans.rescue(
                                snap,
                                action=self._tracked_action_for_request(
                                    snap.request_id
                                ),
                            )
            snaps = [
                snap
                for snap in all_snaps
                if snap.request_id not in self._unanswerable_warned
                and snap.age_s >= self._STALL_THRESHOLD_TOOL
            ]
            if not snaps:
                return
            live_idle = self._is_live_session_idle()
            rescued = orphans.request_ids() if orphans is not None else frozenset()
            for snap in snaps:
                reasons: list[str] = []
                if not snap.writer_ok:
                    reasons.append("no_session_writer")
                # A request shadowed by a newer pending one's buttons is not
                # unanswerable: answering that one brings its keyboard back.
                if visible is not None and not visible and not snap.answerable_by_text:
                    reasons.append("no_keyboard")
                if not reasons:
                    continue
                self._unanswerable_warned.add(snap.request_id)
                fields = {
                    "live_idle": live_idle,
                    "holds_live_session": live_idle,
                    "visible_buttons": len(visible or ()),
                    # #929: queued / shown on a standalone approval message.
                    "rescued": snap.request_id in rescued,
                }
                if (
                    self._cli_probe
                    and snap.kind != "synthetic"
                    and callable(getattr(es, "cli_pending_check", None))
                ):
                    # #837: WARN once the CLI has said whether it still waits.
                    self._cli_probe_due.append((snap, reasons, fields))
                    continue
                self._warn_unanswerable(snap, reasons, fields)
        except Exception as exc:  # noqa: BLE001 - monitor loop must not die
            logger.debug("progress_edits.unanswerable_probe_failed", error=str(exc))

    def _warn_unanswerable(
        self, snap: Any, reasons: list[str], fields: dict[str, Any]
    ) -> None:
        logger.warning(
            "control_request.unanswerable",
            request_id=snap.request_id,
            session_id=snap.session_id,
            channel_id=self.channel_id,
            tool_name=snap.tool_name,
            kind=snap.kind,
            age_s=round(snap.age_s, 1),
            reasons=reasons,
            pid=self.pid,
            **fields,
        )

    async def _finish_cli_pending_checks(self) -> None:
        """#837: one CLI probe for the requests the detector just flagged,
        then their WARNs (``cli_not_pending`` added when the CLI no longer
        lists one). Detect-only: nothing is pruned or answered."""
        due, self._cli_probe_due = self._cli_probe_due, []
        if not due:
            return
        verdicts: dict[str, bool | None] = {}
        try:
            es = getattr(self.stream, "engine_state", None) if self.stream else None
            verdicts = await es.cli_pending_check([s.request_id for s, _r, _f in due])
        except Exception as exc:  # noqa: BLE001 - monitor loop must not die
            logger.debug("control_request.cli_probe_failed", error=str(exc))
        for snap, reasons, fields in due:
            pending = verdicts.get(snap.request_id)
            logger.info(
                "control_request.cli_pending_check",
                request_id=snap.request_id,
                session_id=snap.session_id,
                pending="unknown" if pending is None else pending,
            )
            if pending is False:
                reasons = [*reasons, "cli_not_pending"]
            self._warn_unanswerable(
                snap,
                reasons,
                {**fields, "cli_pending": "unknown" if pending is None else pending},
            )

    def _has_pending_approval(self) -> bool:
        """True while the run is blocked on a user approval.

        #495/#499/#500: this used to inspect presentation state only — the
        most recent non-completed action's ``inline_keyboard`` detail. An
        ExitPlanMode permission request does not carry that key, so a session
        parked for hours on a plan approval was classified ``"normal"`` and
        emitted 88 spurious ``progress_edits.stall_detected`` WARNs.

        The authoritative signal is the engine's own unanswered-control-request
        registry, reached by the same ``engine_state`` duck-typing used for
        ``has_live_background_work`` so non-Claude engines degrade cleanly.
        The presentation-state check is retained as a fallback: it still
        catches approvals that do render an inline keyboard, and it keeps this
        predicate meaningful for engines with no control channel.
        """
        es = getattr(self.stream, "engine_state", None) if self.stream else None
        excluded = self._surfaced_request_ids()
        if excluded:
            # #929 (review amendment 4): a request shown on the run's
            # standalone approval surface is a background agent's wait, not
            # this turn's — it must not turn this turn's genuine stall into a
            # silent expected wait. Only other requests count.
            snaps = self._control_snapshots()
            if snaps is not None:
                if any(s.request_id not in excluded for s in snaps):
                    return True
            else:
                excluded = frozenset()
        if not excluded:
            probe = getattr(es, "awaiting_user_approval", None)
            if callable(probe):
                try:
                    if probe():
                        return True
                except Exception as exc:  # noqa: BLE001 - monitor loop must not die
                    logger.debug("progress_edits.approval_probe_failed", error=str(exc))
        for action_state in reversed(list(self.tracker._actions.values())):
            if not action_state.completed:
                detail = action_state.action.detail
                if excluded and detail.get("request_id") in excluded:
                    return False
                return bool(detail.get("inline_keyboard"))
            break  # only check the most recent
        return False

    def _control_snapshots(self) -> list[Any] | None:
        """The engine's pending control requests, or None when the engine has
        no registry (non-Claude) or the probe failed."""
        es = getattr(self.stream, "engine_state", None) if self.stream else None
        probe = getattr(es, "control_request_snapshot", None)
        if not callable(probe):
            return None
        try:
            return list(probe())
        except Exception as exc:  # noqa: BLE001 - monitor loop must not die
            logger.debug("progress_edits.request_info_probe_failed", error=str(exc))
            return None

    def _oldest_request_wait(self) -> float | None:
        """#1879: how long the oldest request that still waits here has waited;
        None when the engine has no registry of them."""
        excluded = self._surfaced_request_ids()
        snaps = self._control_snapshots()
        if snaps is None:  # #1928: Codex tells of its questions
            es = getattr(self.stream, "engine_state", None) if self.stream else None
            probe = getattr(es, "oldest_question_wait", None)
            return probe() if callable(probe) else None
        return max(
            (s.age_s for s in snaps if s.request_id not in excluded), default=None
        )

    def _request_age(self, info: _PendingRequestInfo | None) -> float | None:
        rid = info.request_id if info is not None else None
        snaps = self._control_snapshots() or []
        return next((s.age_s for s in snaps if s.request_id == rid), None)

    def _surfaced_request_ids(self) -> frozenset[str]:
        """#929: requests a follow-up / wake turn's edits must ignore — they
        live on the run's standalone approval surface. The run-level edits
        never exclude (a pre-result wait on a surfaced request is still this
        run's wait)."""
        if self.run_level or self.orphan_approvals is None:
            return frozenset()
        return self.orphan_approvals.request_ids()

    def _tracked_action_for_request(self, request_id: str) -> Any:
        """#929: the newest uncompleted tracked action for ``request_id``."""
        for action_state in reversed(list(self.tracker._actions.values())):
            if action_state.completed:
                continue
            if action_state.action.detail.get("request_id") == request_id:
                return action_state.action
        return None

    def _feed_orphan_completions(self) -> None:
        """#929: complete the run-level tracker's action for each retired
        surface, so ``_has_pending_approval()``'s presentation fallback can't
        stay True on a stale action (a background agent's tool_result never
        reaches this tracker while live-idle)."""
        orphans = self.orphan_approvals
        if orphans is None:
            return
        factory = EventFactory(self.tracker.engine)
        for action_id, reason in orphans.drain_retired_actions():
            if reason == "completed":
                continue  # the completion event itself already did it
            self.tracker.note_event(
                factory.action_completed(
                    action_id=action_id,
                    kind="warning",
                    title="Permission resolved",
                    ok=True,
                )
            )

    async def _flush_orphans(self) -> None:
        """#929: event-path send / retire of standalone approval surfaces."""
        if self.orphan_approvals is None:
            return
        try:
            await self.orphan_approvals.flush()
            self._feed_orphan_completions()
            await self._delete_card_notes()
        except Exception:  # noqa: BLE001 - never break the render loop
            logger.debug("progress_edits.orphan_flush_failed", exc_info=True)

    async def _sync_orphan_approvals(self) -> None:
        """#929 heartbeat: retire surfaces whose request is no longer
        registered, retry failed sends, re-post due ones. Run-level only."""
        if not self.run_level or self.orphan_approvals is None:
            return
        snaps = self._control_snapshots()
        if snaps is None:
            # No registry / probe failure: never read that as "all answered".
            await self.orphan_approvals.flush()
        else:
            await self.orphan_approvals.sync({s.request_id for s in snaps})
        self._feed_orphan_completions()
        # A note is often sent after its card has gone: catch up here.
        await self._delete_card_notes()

    def _ask_question_text(self, request_id: str | None) -> str | None:
        """#919: the outstanding question of a pending AskUserQuestion.

        Prefers the action's current title — #709's ``advance_ask_action_model``
        keeps it on the outstanding question of a multi-question flow, while
        ``detail["ask_question"]`` stays on Q1 — then falls back to the detail.
        """
        match = None
        for action_state in reversed(list(self.tracker._actions.values())):
            if action_state.completed:
                continue
            detail = action_state.action.detail
            if request_id is not None and detail.get("request_id") == request_id:
                match = action_state.action
                break
            if match is None and detail.get("ask_question"):
                match = action_state.action
        if match is None:
            return None
        from .telegram.render import markdown_to_plain

        # Sent as plain text; masked as sent, and before any cut.
        title = redact_marked_up_secrets(markdown_to_plain(title_markdown(match)))
        title = _ASK_TITLE_PREFIX_RE.sub("", _trim_line(title, 400))
        text = _trim_line(title, 80)
        if not text:
            question = str(match.detail.get("ask_question") or "")
            text = _trim_line(redact_marked_up_secrets(question), 80)
        return text or None

    def _pending_request_info(self) -> _PendingRequestInfo | None:
        """#919: classify the pending request the reminder is about.

        Engine registry first (``control_request_snapshot()``: the request
        whose buttons are visible, #1079 ``keyboard_actions`` order, else the
        newest), else the first tracked action with an inline keyboard in that
        order.
        """
        # #929: requests on the run's standalone approval surface are not
        # this turn's to remind about — remind about the newest other one.
        excluded = self._surfaced_request_ids()
        snaps = [
            s for s in (self._control_snapshots() or []) if s.request_id not in excluded
        ]
        shown = keyboard_actions(self.tracker._actions.values())
        if snaps:
            by_id = {s.request_id: s for s in snaps}
            snap = next(
                (
                    by_id[rid]
                    for a in shown
                    if (rid := a.action.detail.get("request_id")) in by_id
                ),
                None,
            ) or min(snaps, key=lambda s: s.age_s)
            tool_name = snap.tool_name or None
            if snap.kind == "ask":
                return _PendingRequestInfo(
                    kind="question",
                    request_id=snap.request_id,
                    tool_name=tool_name,
                    question=self._ask_question_text(snap.request_id),
                    answerable_by_text=bool(snap.answerable_by_text),
                )
            if (
                snap.kind in ("outline_hold", "synthetic")
                or tool_name == "ExitPlanMode"
            ):
                kind = "plan"
            else:
                kind = "tool"
            return _PendingRequestInfo(
                kind=kind, request_id=snap.request_id, tool_name=tool_name
            )
        for action_state in shown:
            detail = action_state.action.detail
            rid = detail.get("request_id")
            rid = rid if isinstance(rid, str) and rid else None
            if rid is not None and rid in excluded:
                continue
            tool_name = detail.get("tool_name") or None
            if detail.get("ask_question"):
                return _PendingRequestInfo(
                    kind="question",
                    request_id=rid,
                    tool_name=tool_name,
                    question=self._ask_question_text(rid),
                )
            if (
                detail.get("request_type") == "DiscussApproval"
                or tool_name == "ExitPlanMode"
            ):
                return _PendingRequestInfo(
                    kind="plan", request_id=rid, tool_name=tool_name
                )
            if tool_name:
                return _PendingRequestInfo(
                    kind="tool", request_id=rid, tool_name=tool_name
                )
            return _PendingRequestInfo(kind="unknown", request_id=rid)
        return None

    def _request_wait_s(self, info: _PendingRequestInfo | None) -> int | None:
        """#1831: how long the engine waits for an answer before it goes on
        without one (Antigravity's gate), or None when it waits for good."""
        if info is None or info.request_id is None:
            return None
        for action_state in self.tracker._actions.values():
            detail = action_state.action.detail
            if detail.get("request_id") == info.request_id:
                return detail.get("wait_s")
        return None

    def _count_stall_warning(self) -> None:
        """Record that a genuine stall WARNING was emitted (#495).

        Single increment point for ``_total_stall_warn_count`` so future
        suppression rules cannot reintroduce counter drift: if a tick does not
        reach one of the WARNING emissions, it does not count as a stall.
        """
        self._total_stall_warn_count += 1

    def _is_rate_limit_waiting(self) -> bool:
        """True while the engine is inside an upstream rate-limit retry window.

        #495/#499/#500 companion to :meth:`_has_pending_approval` — a throttled
        run resumes by itself, so silence during the retry window is expected
        rather than a stall.
        """
        es = getattr(self.stream, "engine_state", None) if self.stream else None
        probe = getattr(es, "awaiting_rate_limit_retry", None)
        if callable(probe):
            try:
                return bool(probe())
            except Exception as exc:  # noqa: BLE001 - monitor loop must not die
                logger.debug("progress_edits.rate_limit_probe_failed", error=str(exc))
                return False
        return False

    def _is_api_retry_waiting(self) -> bool:
        """#792: True while the engine is backing off before retrying a
        failed API call (Claude's ``system/api_retry``). Duck-typed like
        :meth:`_is_rate_limit_waiting`; engines without the probe → False."""
        es = getattr(self.stream, "engine_state", None) if self.stream else None
        probe = getattr(es, "awaiting_api_retry", None)
        if callable(probe):
            try:
                return bool(probe())
            except Exception as exc:  # noqa: BLE001 - monitor loop must not die
                logger.debug("progress_edits.api_retry_probe_failed", error=str(exc))
                return False
        return False

    def _is_compacting(self) -> bool:
        """#819: True while the engine is compacting its context (Claude's
        ``system/status: compacting``, latched for a bounded window after
        each heartbeat). Duck-typed like :meth:`_is_api_retry_waiting`;
        engines without the probe → False."""
        es = getattr(self.stream, "engine_state", None) if self.stream else None
        probe = getattr(es, "awaiting_compaction", None)
        if callable(probe):
            try:
                return bool(probe())
            except Exception as exc:  # noqa: BLE001 - monitor loop must not die
                logger.debug("progress_edits.compaction_probe_failed", error=str(exc))
                return False
        return False

    def _is_background_waiting(self) -> bool:
        """#975: True while the engine holds its answer for a background
        task (Antigravity's ``awaiting_background``, which bounds a wait agy
        hasn't confirmed itself). Duck-typed like :meth:`_is_compacting`; engines
        without the probe → False."""
        es = getattr(self.stream, "engine_state", None) if self.stream else None
        probe = getattr(es, "awaiting_background", None)
        if callable(probe):
            try:
                return bool(probe())
            except Exception as exc:  # noqa: BLE001 - monitor loop must not die
                logger.debug("progress_edits.background_probe_failed", error=str(exc))
                return False
        return False

    def _background_wait_count(self) -> int:
        es = getattr(self.stream, "engine_state", None) if self.stream else None
        counter = getattr(es, "background_count", None)
        try:
            return max(1, int(counter())) if callable(counter) else 1
        except Exception:  # noqa: BLE001 - monitor loop must not die
            return 1

    def _has_running_tool(self) -> bool:
        """Check if any action is still running (e.g. Bash command, TaskOutput)."""
        for action_state in reversed(list(self.tracker._actions.values())):
            if not action_state.completed:
                return True
            break  # only check the most recent
        return False

    def _has_running_mcp_tool(self) -> str | None:
        """Return the MCP server name if the most recent action is a running MCP tool.

        MCP tool names follow the pattern: mcp__<server>__<tool_name>.
        Returns the server name (e.g. 'cloudflare-observability') or None.
        """
        for action_state in reversed(list(self.tracker._actions.values())):
            if not action_state.completed:
                name = (
                    action_state.action.detail.get("name") or action_state.action.title
                )
                if isinstance(name, str) and name.startswith("mcp__"):
                    parts = name.split("__", 2)
                    return parts[1] if len(parts) >= 2 else name
            break  # only check the most recent
        return None

    def _children_extend_threshold(self, diag: Any, tree_active: bool | None) -> bool:
        """Whether child-process work earns the longer subagent threshold.

        #953: a stopped engine process can't be waiting on subagent work, and
        outside Claude (whose children are Agent/Bash work) a child pid is
        usually permanent — Codex's npm shim wraps the real binary, OpenCode
        keeps MCP servers — so there it counts only while the process tree is
        burning CPU (or on the TCP signal, unchanged).
        """
        if diag is not None and diag.state in _STOPPED_PROC_STATES:
            return False
        if not self._has_active_children(diag):
            return False
        if self.tracker.engine in _CHILD_WORK_ENGINES:
            return True
        return tree_active is True or diag.tcp_total > self._TCP_ACTIVE_THRESHOLD

    def _has_active_children(self, diag: Any) -> bool:
        """True if the process has active child processes or elevated TCP.

        Detects Agent subagent work that runs in child processes after the
        tracked action event has completed.  Uses child PIDs and TCP
        connection count as signals.
        """
        if diag is None or not diag.alive:
            return False
        if diag.child_pids:
            return True
        return diag.tcp_total > self._TCP_ACTIVE_THRESHOLD

    async def _working_child_count(self, diag: Any) -> int:
        """#1779: direct children that may be doing work. Claude Code starts
        its MCP servers in its own process group and every shell command in a
        new one; a child that can't be placed counts."""
        pids = diag.child_pids if diag is not None else []
        if not pids or self.tracker.engine not in _CHILD_WORK_ENGINES:
            return len(pids)
        from .utils import proc_diag

        try:
            scan = await anyio.to_thread.run_sync(proc_diag.cli_children, diag.pid)
        except Exception:  # noqa: BLE001 - monitor loop must not die
            logger.debug("progress_edits.child_scan_failed", exc_info=True)
            scan = None
        if scan is None:
            return len(pids)
        return sum(not scan.in_cli_group(pid) for pid in pids)

    def _detect_stuck_after_tool_result(
        self,
        *,
        cpu_active: bool | None,
    ) -> bool:
        """Return True if the "tool_result received, engine silent" pattern matches.

        Engine-agnostic detector for upstream claude-code#39700 / #41086 /
        #38437 and the mcp-remote undici-idle-body wedge root cause
        (geelen/mcp-remote#226, #107).

        Fires only when ALL of:
          1. Feature flag is on
          2. stream.last_tool_result_at > 0 (a tool_result arrived and has not
             been cleared by a subsequent assistant-turn event — the latch)
          3. Elapsed since tool_result >= stuck_after_tool_result_timeout
          4. cpu_active is True (main process burning cycles, not sleeping on
             I/O cleanly — distinguishes Node event-loop spin from a legitimate
             sleeping process waiting on a child subprocess's work)
          5. No pending approval in action tracker (ExitPlanMode-safe)
          6. Ring buffer frozen for >= 3 checks (reuses the existing signal;
             no new stdout activity)
        """
        if not self._stuck_after_tool_result_enabled:
            return False
        stream = self.stream
        if stream is None:
            return False
        last_tr = getattr(stream, "last_tool_result_at", 0.0) or 0.0
        if last_tr <= 0:
            return False
        tr_elapsed = self.clock() - last_tr
        if tr_elapsed < self._stuck_after_tool_result_timeout:
            return False
        if cpu_active is not True:
            return False
        if self._has_pending_approval():
            return False
        if self._is_compacting():
            # #819: auto-compaction lands exactly after a tool_result and
            # runs silently between heartbeats — the pattern this detector
            # hunts, but not a wedge.
            logger.info(
                "progress_edits.stuck_after_tool_result.suppressed",
                reason="compacting",
                tr_elapsed=tr_elapsed,
            )
            return False
        # #346: skip the detector when the session has legitimate background
        # work armed (Monitor, Bash run_in_background, ScheduleWakeup, etc.).
        # These primitives emit `result` and then park the subprocess waiting
        # for the background deadline/completion — which *looks* identical to
        # a wedge from the detector's POV. Duck-types against the engine_state
        # so this stays engine-agnostic; Claude populates it via #347. Engines
        # without background-task awareness leave engine_state=None and this
        # check no-ops.
        # #558 (REVIEW-2 B1): dispatched per engine — Claude's helper only
        # ever sees a ClaudeStreamState.
        if engine_background_busy(getattr(stream, "engine_state", None)):
            logger.info(
                "progress_edits.stuck_after_tool_result.suppressed",
                reason="live_background_work",
                tr_elapsed=tr_elapsed,
            )
            return False
        # Reuse the existing frozen-ring-buffer escalation threshold (3) so
        # this detector never fires before the user has seen the generic
        # frozen-ring warning it escalates from.
        return self._frozen_ring_count >= 3

    async def _try_recover_mcp_adapter(self, diag: Any) -> list[int]:
        """SIGTERM known MCP adapter child processes.

        Returns the list of PIDs signalled. Conservative: only targets
        children whose /proc/<pid>/cmdline matches a known MCP adapter
        substring (see _MCP_ADAPTER_CMDLINE_HINTS). SIGTERM (not SIGKILL)
        so the adapter closes its SSE connection cleanly, which is what
        unblocks the parent engine's reader.
        """
        if diag is None or not getattr(diag, "child_pids", None):
            return []
        from .utils.proc_diag import read_cmdline

        victims: list[int] = []
        for child_pid in diag.child_pids:
            cmd = read_cmdline(child_pid)
            if cmd is None:
                continue
            low = cmd.lower()
            if any(h in low for h in _MCP_ADAPTER_CMDLINE_HINTS):
                try:
                    os.kill(child_pid, _signal.SIGTERM)
                    victims.append(child_pid)
                except (ProcessLookupError, PermissionError):
                    continue
        return victims

    async def _handle_stuck_after_tool_result(
        self,
        *,
        diag: Any,
        mcp_server: str | None,
        last_action: str | None,
    ) -> str:
        """Tiered recovery for stuck-after-tool_result.

        Returns:
            "logged"     - Tier 1 only, first detection this episode
            "recovery"   - Tier 2 attempted, waiting to see if engine recovers
            "cancelled"  - Tier 3 fired, cancel_event set, signal_send closed
        """
        now = self.clock()
        state = self._stuck_state
        stream = self.stream
        last_tr = getattr(stream, "last_tool_result_at", 0.0) if stream else 0.0

        # Tier 1: log on first detection
        if state is None:
            state = _StuckAfterToolResultState(first_detected_at=now)
            self._stuck_state = state
            logger.warning(
                "progress_edits.stuck_after_tool_result",
                channel_id=self.channel_id,
                pid=self.pid,
                mcp_server=mcp_server,
                seconds_since_tool_result=round(now - last_tr, 1)
                if last_tr > 0
                else None,
                last_action=last_action,
                last_event_type=(
                    getattr(stream, "last_event_type", None) if stream else None
                ),
                frozen_ring_count=self._frozen_ring_count,
                child_pids=list(diag.child_pids) if diag and diag.child_pids else [],
                tcp_established=diag.tcp_established if diag else None,
                upstream_issue="claude-code#39700",
            )
            return "logged"

        # Tier 2: adapter-kill recovery (once per episode). When recovery is
        # disabled we still mark the attempt so Tier 3 can fire after the
        # configured delay — otherwise the wedge would suppress notifications
        # forever without ever cancelling.
        if not state.recovery_attempted:
            killed = (
                await self._try_recover_mcp_adapter(diag)
                if self._stuck_after_tool_result_recovery_enabled
                else []
            )
            state.recovery_attempted = True
            state.recovery_attempted_at = now
            logger.warning(
                "progress_edits.stuck_after_tool_result.recovery_attempt",
                channel_id=self.channel_id,
                pid=self.pid,
                killed_pids=killed,
                mcp_server=mcp_server,
                recovery_enabled=self._stuck_after_tool_result_recovery_enabled,
            )
            return "recovery"

        # Tier 3: final cancel if recovery did not restore the engine
        since_recovery = now - state.recovery_attempted_at
        if (
            state.recovery_attempted
            and since_recovery >= self._stuck_after_tool_result_recovery_delay
            and not state.cancelled
        ):
            state.cancelled = True
            logger.warning(
                "progress_edits.stuck_after_tool_result.cancel",
                channel_id=self.channel_id,
                pid=self.pid,
                since_recovery_s=round(since_recovery, 1),
                mcp_server=mcp_server,
            )
            if self.cancel_event is not None:
                self.cancel_event.set()
            try:
                await self.transport.send(
                    channel_id=self.channel_id,
                    message=RenderedMessage(text=_STUCK_AFTER_TOOL_RESULT_NOTICE),
                    options=SendOptions(thread_id=self.thread_id),
                )
            except Exception:  # noqa: BLE001
                logger.debug(
                    "progress_edits.stuck_after_tool_result.notify_failed",
                    exc_info=True,
                )
            self.signal_send.close()
            return "cancelled"

        # Still within recovery_delay — wait for next tick.
        return "recovery"

    def _current_action(self) -> ActionState | None:
        """The newest action still running, else the newest. #1779: a finished
        row (a rate-limit note) can come after the command being waited on."""
        newest_first = list(reversed(self.tracker._actions.values()))
        running = (a for a in newest_first if not a.completed)
        return next(running, newest_first[0] if newest_first else None)

    def _last_action_summary(self) -> str | None:
        """Return a short description of the current action."""
        if (action_state := self._current_action()) is not None:
            a = action_state.action
            status = "running" if not action_state.completed else "done"
            return f"{a.kind}:{a.title} ({status})"
        return None

    def _last_action_display(self) -> str | None:
        """#919: user-facing ``Last:`` text — the current action's title, first
        line only, no ``kind:`` prefix and no ``(status)`` suffix. The raw
        :meth:`_last_action_summary` form stays for log fields."""
        if (action_state := self._current_action()) is not None:
            title = redact_error_secrets(action_state.action.title or "")  # #1774
            line = _trim_line(title, 80)
            # #1779: a later line may be the one still running.
            if "\n" in title.strip() and not line.endswith("…"):
                line += " …"
            return line or None
        return None

    async def _run_loop(self, bg_tg: anyio.abc.TaskGroup) -> None:
        while True:
            while self.rendered_seq == self.event_seq:
                try:
                    await self.signal_recv.receive()
                except anyio.EndOfStream:
                    return

            # #591: final answer already delivered (or being delivered) —
            # consume the wakeup without repainting so a late progress
            # render can't overwrite the final message.
            if self._finalizing:
                self.rendered_seq = self.event_seq
                # #929: surface a request that has nowhere else to render.
                if self.orphan_approvals is not None and self.orphan_approvals.has_work:
                    bg_tg.start_soon(self._flush_orphans)
                continue

            # Debounce: never delay the first render; after that, batch events.
            if self._has_rendered and self._min_render_interval > 0:
                elapsed_since = self.clock() - self._last_render_at
                if elapsed_since < self._min_render_interval:
                    await self._sleep(self._min_render_interval - elapsed_since)

            seq_at_render = self.event_seq
            now = self.clock()
            try:
                state = _card_snapshot(
                    self.tracker,
                    resume_formatter=self.resume_formatter,
                    context_line=self.context_line,
                )
                if (block := self._background_block()) is not None:
                    state = dataclasses.replace(state, background=block)
                rendered = self.presenter.render_progress(
                    state,
                    elapsed_s=now - self.started_at,
                    label=self.label,
                    now=now,
                )
            except Exception:  # noqa: BLE001
                # #1221: a progress repaint is best-effort; a render error
                # escaping here cancelled the whole run. Skip this edit.
                if not self._render_failed_logged:
                    self._render_failed_logged = True
                    logger.warning(
                        "progress.render_failed",
                        channel_id=self.channel_id,
                        exc_info=True,
                    )
                self.rendered_seq = seq_at_render
                continue
            # Detect approval button transitions for push notification
            new_kb = rendered.extra.get("reply_markup", {}).get("inline_keyboard", [])
            old_kb = (
                self.last_rendered.extra.get("reply_markup", {}).get(
                    "inline_keyboard", []
                )
                if self.last_rendered
                else []
            )
            has_approval = len(new_kb) > 1
            had_approval = len(old_kb) > 1
            # Track raw source state before stripping (#163)
            source_has_approval = has_approval

            # When outline has been sent (visible or already cleaned up),
            # strip approval buttons from the progress message — the outline
            # message has the canonical approval buttons.  (#163)
            # Only strip for outline-related approvals (DiscussApproval),
            # not for regular tool approvals (e.g. Write with diff preview).
            # #683: ask the action that actually SUPPLIED the rendered keyboard,
            # not "is any uncompleted DiscussApproval action around". The
            # synthetic claude.discuss_approve.N action used to linger
            # uncompleted for the whole run, so this `any()` stayed True and
            # stripped EVERY later approval keyboard down to the cancel row —
            # an AskUserQuestion rendered its question text with no option
            # buttons and the run was unanswerable. #1079: the same choice as
            # TelegramPresenter.render_progress (``keyboard_action``).
            _current_is_outline = False
            _kb_tool: str | None = None  # #822
            _kb_request_id: str | None = None
            _outline_text: str | None = None
            _a = keyboard_action(state.actions)
            if _a is not None:
                _current_is_outline = (
                    _a.action.detail.get("request_type") == "DiscussApproval"
                )
                _kb_tool = _a.action.detail.get("tool_name")
                _kb_request_id = _a.action.detail.get("request_id")
                if _current_is_outline and self._outline_action != _a.action.id:
                    # #1835: only the text of the request these buttons answer.
                    _outline_text = _a.action.detail.get("outline_full_text")
                    if _outline_text and self._outline_action is not None:
                        self._outline_sent = False  # that was an earlier plan
                        bg_tg.start_soon(
                            self._delete_outlines, list(self._outline_refs)
                        )
                        self._outline_refs.clear()
            if self._outline_sent and has_approval and _current_is_outline:
                cancel_row = new_kb[-1:]  # keep only the cancel row
                rendered = RenderedMessage(
                    text=rendered.text,
                    extra={
                        **rendered.extra,
                        "reply_markup": {"inline_keyboard": cancel_row},
                    },
                )
                new_kb = cancel_row
                has_approval = False
                # Suppress the push notification for the next real approval
                # buttons — the user just interacted with the outline and
                # doesn't need another "Action required" push.
                self._outline_just_resolved = True

            pending_notify: str | None = None
            notify_about = self._asked_by(_kb_request_id)
            notify_seq = self._approval_notify_seq
            card_moved = (
                has_approval
                and had_approval
                and _kb_request_id is not None
                and _kb_request_id != self._approval_card_request_id
            )
            self._approval_card_request_id = _kb_request_id if has_approval else None
            try:
                # Send full outline as separate message(s) when approval buttons appear
                if has_approval and _outline_text and not self._outline_sent:
                    assert _a is not None
                    self._outline_sent = True
                    self._outline_action = _a.action.id
                    # Full keyboard (including cancel) for outline msg (#163)
                    approval_kb = {"inline_keyboard": new_kb}
                    await self._send_outline(
                        _outline_text,
                        bg_tg,
                        approval_keyboard=approval_kb,
                        session_id=state.resume.value if state.resume else None,
                    )
                    # Strip approval from progress this cycle too — outline
                    # message has the canonical buttons (#163)
                    cancel_row = new_kb[-1:]
                    rendered = RenderedMessage(
                        text=rendered.text,
                        extra={
                            **rendered.extra,
                            "reply_markup": {"inline_keyboard": cancel_row},
                        },
                    )
                    new_kb = cancel_row
                    has_approval = False

                if has_approval and not had_approval and not self._approval_notified:
                    self._approval_notified = True
                    # After an outline flow, skip one notification cycle —
                    # the user just approved/denied via outline buttons and
                    # doesn't need a duplicate "Action required" push.
                    if self._outline_just_resolved:
                        self._outline_just_resolved = False
                    else:
                        # #1083: sent after this cycle's edit (below) has
                        # landed. The outbox sends a new message before a
                        # pending edit, so starting it here let the push
                        # arrive seconds before the buttons it points at.
                        pending_notify = self._approval_notify_text(_a)
                elif card_moved and _kb_request_id is not None:
                    # A push still in flight names the answered request.
                    self._approval_notify_seq += 1
                    notify_seq = self._approval_notify_seq
                    bg_tg.start_soon(
                        self._notify_moved_approval,
                        _kb_request_id,
                        self._approval_notify_text(_a),
                        notify_seq,
                        notify_about,
                    )
                elif had_approval and not has_approval:
                    ref_to_delete = self._approval_notify_ref
                    self._approval_notify_ref = None
                    self._approval_notify_seq += 1
                    self._approval_notified = False
                    if ref_to_delete is not None:
                        self._persist_approval_notify(None)

                        async def _delete_notify(ref: MessageRef) -> None:
                            try:
                                with message_kind("approval_notify"):
                                    await self.transport.delete(ref=ref)
                            except Exception:  # noqa: BLE001
                                logger.debug(
                                    "progress_edits.notify_delete_failed",
                                    exc_info=True,
                                )

                        bg_tg.start_soon(_delete_notify, ref_to_delete)

                # Delete outline messages when approval is resolved.
                # Triggers on: buttons disappear (had→!has), OR keyboard
                # content changes (old approval replaced by new one, e.g.
                # ExitPlanMode → Write). Not while its own request still
                # waits: another request's buttons came and went (#1835). And
                # when it's over without a tap (withdrawn, plan sent back).
                outline_over = next(
                    (
                        a.completed
                        for a in state.actions
                        if a.action.id == self._outline_action
                    ),
                    None,
                )
                if self._outline_refs and (
                    outline_over
                    or (
                        outline_over is None
                        and had_approval
                        and (not has_approval or new_kb != old_kb)
                    )
                ):
                    outline_refs = list(self._outline_refs)
                    self._outline_refs.clear()

                    bg_tg.start_soon(self._delete_outlines, outline_refs)

                # Reset outline state when source stops providing approval,
                # so future ExitPlanMode can show buttons on progress (#163)
                if self._outline_sent and not source_has_approval:
                    self._outline_sent = False

                # #948: the debounce sleep and sends above can outlast the
                # turn being finalised. Re-check under the lock
                # ``stop_repaints`` takes, so a stale repaint is never sent
                # after (and over) the final edit.
                async with self._edit_lock:
                    if rendered != self.last_rendered and not self._finalizing:
                        # Log keyboard transitions at info level for #103/#104 diagnostics
                        if has_approval and not had_approval:
                            logger.info(
                                "progress_edits.keyboard_attach",
                                channel_id=self.channel_id,
                                message_id=self.progress_ref.message_id,
                                keyboard_rows=len(new_kb),
                                request_id=_kb_request_id,
                                tool_name=_kb_tool,
                            )
                        logger.debug(
                            "transport.edit_message",
                            channel_id=self.channel_id,
                            message_id=self.progress_ref.message_id,
                            rendered=rendered.text,
                        )
                        # #1411: a change of approval buttons jumps the
                        # outbox queue (KEYBOARD_PRIORITY).
                        kb_changed = new_kb != old_kb and (
                            len(new_kb) > 1 or len(old_kb) > 1
                        )
                        with message_kind("keyboard" if kb_changed else "progress"):
                            edited = await self.transport.edit(
                                ref=self.progress_ref,
                                message=rendered,
                                wait=has_approval and not had_approval,
                            )
                        if edited is not None:
                            self.last_rendered = rendered
                            self._last_render_at = self.clock()
                            self._has_rendered = True
                        elif has_approval:
                            logger.warning(
                                "progress_edits.keyboard_edit_failed",
                                channel_id=self.channel_id,
                                message_id=self.progress_ref.message_id,
                                keyboard_rows=len(new_kb),
                            )
            except Exception:  # noqa: BLE001
                # Transport errors (timeouts, network issues) are best-effort —
                # never crash a run because a progress edit failed to send.
                logger.warning("progress_edits.transport_error", exc_info=True)
            if pending_notify is not None:
                bg_tg.start_soon(
                    self._send_approval_notify, pending_notify, notify_seq, notify_about
                )

            self.rendered_seq = seq_at_render

    def _approval_notify_text(self, shown: ActionState | None) -> str:
        """#1816: the push names the request, secrets masked. Only the tool of
        a Claude card: its parameters are already cut short there, so a key in
        them could no longer be told from other text."""
        from .telegram.render import markdown_to_plain

        base = "Action required \u2014 approval needed"
        name = ""
        if shown is not None:
            title, detail = shown.action.title or "", shown.action.detail
            if detail.get("ask_question"):
                base = question_notify_text(self.tracker.engine)
                name = _ASK_TITLE_PREFIX_RE.sub("", title_markdown(shown.action))
            else:
                name = first_line(title).partition(" - ")[2]
                if name.startswith("tool: "):
                    name = escape_markdown(str(detail.get("tool_name") or ""))
        # The mask reads the text as sent, before any cut.
        name = " ".join(markdown_to_plain(name).split())
        name = redact_marked_up_secrets(name)
        return f"{base}: {_trim_line(name, 100)}" if name.strip() else base

    def _asked_by(self, request_id: str | None) -> tuple[str, int | None] | None:
        """#1817: what a push or reminder for *request_id* is about."""
        from .telegram.tap_guard import asked_by

        return asked_by(request_id) if request_id else None

    def _note_notice(
        self, ref: MessageRef, about: tuple[str, int | None] | None
    ) -> None:
        from .telegram.tap_guard import note_notice

        if about is not None:
            chat, message = cast(int, self.channel_id), cast(int, ref.message_id)
            note_notice(chat, message, *about)
            self._notices.append(message)

    async def _notify_moved_approval(
        self,
        request_id: str,
        text: str,
        seq: int,
        about: tuple[str, int | None] | None,
    ) -> None:
        """#1793: the card moved on to a request that was already waiting. Push
        again, in place of the last push, unless it is answered first: no ping
        while the user taps through several."""
        with anyio.move_on_after(self._approval_moved_notify_delay_s):
            await self._run_loop_done.wait()
            return
        if (
            self._finalizing
            or seq != self._approval_notify_seq
            or request_id != self._approval_card_request_id
        ):
            return
        snaps = self._control_snapshots()
        if snaps is not None and request_id not in {s.request_id for s in snaps}:
            return
        logger.info(
            "progress_edits.approval_moved_notify",
            channel_id=self.channel_id,
            request_id=request_id,
        )
        self._approval_notify_seq += 1  # #1319: a push still in flight is stale
        await self._send_approval_notify(
            text, self._approval_notify_seq, about, replace=self._approval_notify_ref
        )

    async def _send_approval_notify(
        self,
        text: str,
        seq: int,
        about: tuple[str, int | None] | None = None,
        *,
        replace: MessageRef | None = None,
    ) -> None:
        """The "Action required" push, a reply to the progress message.

        #1319: the push can land seconds later (group pacing), after its
        approval was answered, after the next approval's push, or after the
        run ended. The outbox sends it even when this task is cancelled, so
        the wait is shielded (bounded) and a stale push is deleted on landing
        without touching the next approval's ref.
        """
        if seq != self._approval_notify_seq:
            return
        try:
            with (
                anyio.move_on_after(_NOTIFY_LANDING_TIMEOUT_S, shield=True),
                message_kind("approval_notify"),
            ):
                ref = await self.transport.send(
                    channel_id=self.channel_id,
                    message=RenderedMessage(text=text),
                    options=SendOptions(
                        notify=True,
                        reply_to=self.progress_ref,
                        thread_id=self.thread_id,
                        replace=replace,
                    ),
                )
                if ref is None:
                    return
                if seq != self._approval_notify_seq:
                    await self.transport.delete(ref=ref)
                    return
                self._approval_notify_ref = ref
                self._note_notice(ref, about)
                self._persist_approval_notify(int(ref.message_id))
        except Exception:  # noqa: BLE001
            logger.debug("progress_edits.notify_send_failed", exc_info=True)

    def _persist_approval_notify(self, message_id: int | None) -> None:
        """#1084: keep the approval push beside its progress message in
        ``active_progress.json`` (``None`` forgets it), so a restart's orphan
        cleanup deletes the push along with the card's buttons. A progress
        message that isn't tracked (already released) is left alone."""
        if _PROGRESS_PERSISTENCE_PATH is None or self.progress_ref is None:
            return
        from .telegram.progress_persistence import set_progress_notify

        try:
            set_progress_notify(
                _PROGRESS_PERSISTENCE_PATH,
                f"{self.channel_id}:{self.progress_ref.message_id}",
                message_id,
            )
        except Exception:  # noqa: BLE001 — persistence is best-effort
            logger.debug("progress_edits.notify_persist_failed", exc_info=True)

    _STALL_THRESHOLD_SECONDS: float = 300.0  # 5 minutes
    _STALL_THRESHOLD_TOOL: float = 600.0  # 10 minutes when a tool is actively running
    _STALL_THRESHOLD_MCP_TOOL: float = 900.0  # 15 min for MCP tools (network-bound)
    _STALL_THRESHOLD_SUBAGENT: float = 900.0  # 15 min for child process / subagent work
    # #526 rc20 follow-up: two-tier threshold for approval-pending stalls.
    # First reminder fires at 600 s so users get a reassuring "tap a button
    # above" message within the same window as a normal-tool stall (10 min)
    # — without it, nsd evidence (2026-05-18) showed users ``/cancel``-ing
    # productive sessions after ~13 min of silence. Subsequent reminders
    # fall back to 1800 s (30 min) so the chat doesn't get noisy on long
    # deliberations.
    _STALL_THRESHOLD_APPROVAL_FIRST: float = 600.0
    _STALL_THRESHOLD_APPROVAL: float = 1800.0  # refire threshold after first
    # #929: how long a registered request may sit with no visible button
    # before the rescue path surfaces it on a standalone message.
    _ORPHAN_RESCUE_GRACE_S: float = 30.0
    # How long a dead, already-answered run's process must stay dead before
    # the #650 silent reap: longer than a bounded Telegram delivery
    # (twice the client's 30 s message timeout) still holding the stream.
    _REAP_DEAD_GRACE_S: float = 90.0
    _STALL_MAX_WARNINGS: int = 10  # absolute cap
    _STALL_MAX_WARNINGS_NO_PID: int = 3  # aggressive cap when pid=None + no events
    _TCP_ACTIVE_THRESHOLD: int = 20  # TCP connections above this suggest active work
    # #333 Tier 2: post-result idle limbo threshold. The Claude watchdog
    # (claude.py:_post_result_idle_watchdog + _post_result_subcountdown)
    # closes the subprocess within ``post_result_idle_timeout`` (600 s) +
    # 5 s SIGTERM grace + observation slack. If we're still in post-
    # result idle past this point with no other expected-wait signal,
    # Tier 1 missed an edge case — stop suppressing auto-cancel.
    _POST_RESULT_LIMBO_THRESHOLD_S: float = 660.0

    async def stop_repaints(self) -> None:
        """#948: stop progress repaints before a final edit of this message.

        Sets ``_finalizing`` (no new repaint starts), then waits for a repaint
        already being handed to the transport, so the caller's final edit is
        enqueued after it — the outbox coalesces same-message edits, so the
        final supersedes it or follows it, and never the other way round.
        """
        self._finalizing = True
        await self.drop_starting_card()
        async with self._edit_lock:
            pass

    async def drop_starting_card(self) -> None:
        """#1812: drop a "starting" edit still waiting for its slot in the
        group send limit, so the run's end needn't wait for it. One already on
        its way is not affected; it still holds ``_edit_lock``."""
        drop = getattr(self.transport, "drop_pending_edit", None)
        if self.starting_card and self.progress_ref is not None and callable(drop):
            await drop(ref=self.progress_ref)

    def note_final(self, evt: UntetherEvent) -> None:
        """#591: record a terminal CompletedEvent WITHOUT scheduling a repaint.

        Used by the early final-answer delivery path: the tracker must see
        the event so the final snapshot renders completed actions/usage, but
        bumping ``event_seq`` would wake ``_run_loop`` into painting one more
        *progress* frame that races the final answer edit on the same
        Telegram message. ``_finalizing`` makes any already-queued wakeup a
        no-op too.
        """
        self.tracker.note_event(evt)
        self._finalizing = True

    async def on_event(self, evt: UntetherEvent) -> None:
        if not self.tracker.note_event(evt):
            return
        # #709: an AskUserQuestion control action is advanced by the `aq`
        # callback handler, not by further engine events — bind it to this
        # tracker so the handler can move the MODEL and the heartbeat
        # re-render agrees with what the user was just shown.
        if isinstance(evt, ActionEvent) and evt.action.detail.get("ask_flow"):
            _ask_rid = evt.action.detail.get("request_id")
            if isinstance(_ask_rid, str) and _ask_rid:
                register_ask_action_model(_ask_rid, self.tracker, str(evt.action.id))
        # #1411: any request's buttons can be retired by its tap handler.
        if (
            isinstance(evt, ActionEvent)
            and evt.phase == "started"
            and evt.action.detail.get("inline_keyboard")
        ):
            _kb_rid = evt.action.detail.get("request_id")
            if isinstance(_kb_rid, str) and _kb_rid:
                _KEYBOARD_ACTIONS[_kb_rid] = (self, str(evt.action.id))
                _KEYBOARD_ACTIONS_TS[_kb_rid] = time.monotonic()
                bind_request_stop(_kb_rid, self.cancel_event)
        if isinstance(evt, ActionEvent) and evt.phase == "completed":
            # Withdrawn, timed out or cancelled: an answer has closed them.
            await self._close_question_messages(str(evt.action.id))
        # #929: a keyboard action reaching the run-level edits after the run's
        # final was delivered (``_finalizing``) has no visible host — the
        # turn router took no turn for it (a background agent asking while
        # the live session is idle). Hand it to the standalone surface; the
        # ``_run_loop`` wakeup below flushes it. Completions retire surfaces.
        orphans = self.orphan_approvals
        if orphans is not None and isinstance(evt, ActionEvent):
            if evt.phase == "completed":
                orphans.note_completed(str(evt.action.id))
            elif (
                evt.phase == "started"
                and self.run_level
                and self._finalizing
                and evt.action.detail.get("inline_keyboard")
            ):
                orphans.offer(evt.action)
        # #1284: stall bookkeeping runs without a progress message too, or
        # the monitor would read a busy run as silent.
        now = self.clock()
        if self._stall_warned:
            elapsed_stall = now - self._last_event_at
            logger.info(
                "progress_edits.stall_recovered",
                channel_id=self.channel_id,
                stall_seconds=round(elapsed_stall, 1),
                stall_warn_count=self._stall_warn_count,
            )
            self._stall_warned = False
            self._stall_warn_count = 0
            # Keep _prev_diag so next stall episode has a CPU baseline
            self._frozen_ring_count = 0
            self._prev_recent_events = None
        # Clear stuck-after-tool_result episode state (#322) on any event —
        # covers both organic recovery and Tier 2 recovery where SIGTERM'ing
        # the adapter lets the engine resume. Outside the stall-recovered
        # branch because a stuck-state can exist without _stall_warned=True
        # when the detector fired before a generic stall warning did.
        if self._stuck_state is not None:
            logger.info(
                "progress_edits.stuck_after_tool_result.recovered",
                channel_id=self.channel_id,
                pid=self.pid,
                seconds_since_first_detected=round(
                    now - self._stuck_state.first_detected_at, 1
                ),
                recovery_was_attempted=self._stuck_state.recovery_attempted,
            )
            self._stuck_state = None
        self._last_event_at = now
        self.engine_event_count += 1
        self.event_seq += 1
        try:
            self.signal_send.send_nowait(None)
        except anyio.WouldBlock:
            pass
        except (anyio.BrokenResourceError, anyio.ClosedResourceError):
            pass

    async def _delete_outlines(self, refs: list[MessageRef]) -> None:
        for ref in refs:
            try:
                with message_kind("outline"):
                    await self.transport.delete(ref=ref)
            except Exception:  # noqa: BLE001
                logger.debug("progress_edits.outline_delete_failed", exc_info=True)

    async def _send_outline(
        self,
        text: str,
        bg_tg: anyio.abc.TaskGroup,
        *,
        approval_keyboard: dict[str, Any] | None = None,
        session_id: str | None = None,
    ) -> None:
        """Send plan outline as separate ephemeral message(s).

        Splits long outlines across multiple messages to avoid Telegram's
        4096 char limit.  Each chunk is rendered from markdown to Telegram
        entities so headings, bold, code etc. display correctly.  The last
        message gets the approve/deny keyboard so the user doesn't have to
        scroll up.  Refs are tracked in ``_outline_refs`` and registered in
        the module-level ``_OUTLINE_REGISTRY`` so the callback handler can
        delete them on approve/deny.
        """
        # Local import to avoid circular dependency (telegram.bridge → runner_bridge)
        from .telegram.render import render_markdown, split_markdown_body

        max_chars = 3500  # leave room for entities/overhead
        chunks = split_markdown_body(text, max_chars) or [text]

        async def _send_part(part: str, keyboard: dict[str, Any] | None) -> bool:
            try:
                rendered_text, entities = render_markdown(part)
                extra: dict[str, Any] = {"entities": entities}
                if keyboard:
                    extra["reply_markup"] = keyboard
                with message_kind("outline"):
                    ref = await self.transport.send(
                        channel_id=self.channel_id,
                        message=RenderedMessage(text=rendered_text, extra=extra),
                        options=SendOptions(
                            reply_to=self.progress_ref,
                            notify=False,
                            thread_id=self.thread_id,
                        ),
                    )
            except Exception:  # noqa: BLE001
                logger.warning(
                    "progress_edits.outline_send_failed",
                    channel_id=self.channel_id,
                    exc_info=True,
                )
                return False
            if ref is None:
                return False
            self._outline_refs.append(ref)
            return True

        async def _do_send() -> None:
            self._outline_answerable = True
            sent = [await _send_part(part, None) for part in chunks[:-1]]
            whole = all(sent)
            # #1835: the buttons only under a plan shown in full.
            if not (whole and await _send_part(chunks[-1], approval_keyboard)):
                if whole and len(chunks) == 1:
                    return  # nothing is up: the standalone card takes over
                if not whole:
                    await _send_part(chunks[-1], None)
                self._outline_answerable = await _send_part(
                    OUTLINE_INCOMPLETE_TEXT, _without_approve(approval_keyboard)
                )
            # Register in module-level registry so callback handler can
            # trigger immediate deletion on approve/deny.
            if session_id and self._outline_refs:
                register_outline_cleanup(session_id, self.transport, self._outline_refs)

        bg_tg.start_soon(_do_send)

    async def _send_approval_reminder(
        self, text: str, info: _PendingRequestInfo | None, mins: int
    ) -> None:
        """#920: send (or replace) the one pending-approval reminder.

        ``SendOptions.replace`` makes the outbox delete the previous copy only
        after the new one landed, so a failed send never leaves zero
        reminders; on a failed send the previous ref is kept.
        """
        self._approval_first_reminder_sent = True
        self._approval_reminded_at = self.clock()
        previous = self._approval_reminder_ref
        about = self._asked_by(info.request_id if info else None)
        try:
            with message_kind("approval_reminder"):
                ref = await self.transport.send(
                    channel_id=self.channel_id,
                    message=RenderedMessage(text=text),
                    options=SendOptions(thread_id=self.thread_id, replace=previous),
                )
        except Exception:  # noqa: BLE001
            logger.debug("progress_edits.stall_notify_failed", exc_info=True)
            return
        if ref is None:
            return
        self._note_notice(ref, about)
        self._approval_reminder_ref = ref
        self._approval_reminder_request_id = info.request_id if info else None
        logger.info(
            "progress_edits.approval_reminder_sent",
            channel_id=self.channel_id,
            request_kind=info.kind if info else "unknown",
            request_id=self._approval_reminder_request_id,
            mins=mins,
            replaced=previous is not None,
            message_id=ref.message_id,
        )

    async def _retire_approval_reminder(self, reason: str) -> None:
        """#920: delete the pending-approval reminder (edit it to "no longer
        waiting" if the delete fails, e.g. a > 48 h old message)."""
        ref = self._approval_reminder_ref
        if ref is None:
            return
        request_id = self._approval_reminder_request_id
        self._approval_reminder_ref = None
        self._approval_reminder_request_id = None
        if reason in ("resolved", "superseded"):
            self._approval_first_reminder_sent = False
        deleted = False
        try:
            with message_kind("approval_reminder"):
                deleted = bool(await self.transport.delete(ref=ref))
        except Exception:  # noqa: BLE001
            deleted = False
        if not deleted:
            with contextlib.suppress(Exception), message_kind("approval_reminder"):
                await self.transport.edit(
                    ref=ref, message=RenderedMessage(text="✅ No longer waiting.")
                )
        logger.info(
            "progress_edits.approval_reminder_retired",
            channel_id=self.channel_id,
            request_id=request_id,
            reason=reason,
            deleted=deleted,
            message_id=ref.message_id,
        )

    async def _retire_stall_notice(self) -> None:
        """#1711: delete the stall notice once its run is done."""
        ref = self._stall_notice_ref
        if ref is None:
            return
        self._stall_notice_ref = None
        try:
            with message_kind("ephemeral"):
                await self.transport.delete(ref=ref)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "ephemeral.delete.failed",
                chat_id=self.channel_id,
                message_id=ref.message_id,
                error=str(exc),
                error_type=exc.__class__.__name__,
            )

    async def _maybe_retire_approval_reminder(self) -> None:
        """#920: heartbeat check — retire the reminder once its request is
        answered (``resolved``) or replaced by a newer one (``superseded``)."""
        if not self._has_pending_approval():
            self._approval_first_reminder_sent = False
            await self._retire_approval_reminder("resolved")
            return
        rid = self._approval_reminder_request_id
        if self._approval_reminder_ref is None or rid is None:
            return
        snaps = self._control_snapshots()
        if snaps is None:
            return
        if rid not in {snap.request_id for snap in snaps}:
            await self._retire_approval_reminder("superseded")

    async def _close_question_messages(self, action_id: str | None = None) -> None:
        """#1820: for the question of one card row, or all of this card's."""
        for rid in list(_QUESTION_MESSAGES):
            tracker, asked_by = _ASK_ACTION_MODEL.get(rid, (None, None))
            if tracker is self.tracker and action_id in (None, asked_by):
                await close_question_messages(rid, QUESTION_CLOSED)

    async def _delete_card_notes(self, *, run_end: bool = False) -> None:
        if self.orphan_approvals is not None:
            for card in self.orphan_approvals.gone_card_ids():
                await self.delete_notes(card, run_end=run_end)

    async def delete_notes(self, anchor: MessageId, *, run_end: bool = False) -> None:
        """Delete the notes button taps left under one message ("✅ Approved
        permission request"). Until ``run_end``, "📋 Asked Claude Code to
        outline the plan" stays while the plan's own buttons still edit it."""
        from .telegram.commands.claude_control import _DISCUSS_FEEDBACK_REFS

        key = (self.channel_id, anchor)
        _EPHEMERAL_MSGS_TS.pop(key, None)  # #203: keep ts map in sync
        for ref in _EPHEMERAL_MSGS.pop(key, []):
            if not run_end and ref in _DISCUSS_FEEDBACK_REFS.values():
                register_ephemeral_message(self.channel_id, anchor, ref)
                continue
            try:
                with message_kind("ephemeral"):
                    await self.transport.delete(ref=ref)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "ephemeral.delete.failed",
                    chat_id=self.channel_id,
                    message_id=ref.message_id,
                    error=str(exc),
                    error_type=exc.__class__.__name__,
                )

    async def delete_ephemeral(self) -> None:
        """Delete any tracked ephemeral notification messages."""
        from .telegram.tap_guard import forget_notice

        await self._close_question_messages()
        for message_id in self._notices:
            forget_notice(cast(int, self.channel_id), message_id)
        self._notices.clear()
        self._approval_notify_seq += 1  # #1319: a push still in flight is stale
        if self._approval_notify_ref is not None:
            try:
                with message_kind("approval_notify"):
                    await self.transport.delete(ref=self._approval_notify_ref)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "ephemeral.delete.failed",
                    chat_id=self.channel_id,
                    message_id=self._approval_notify_ref.message_id,
                    error=str(exc),
                    error_type=exc.__class__.__name__,
                )
            self._approval_notify_ref = None
            self._persist_approval_notify(None)
        # #920: then the pending-approval reminder (run end / turn close).
        await self._retire_approval_reminder("run_end")
        await self._retire_stall_notice()
        # #929: then (run-level only — turn edits share the reference) the
        # standalone approval surfaces; the session is closing, and closing
        # stdin rejects their requests.
        if self.run_level and self.orphan_approvals is not None:
            try:
                await self.orphan_approvals.aclose("run_end")
                await self._delete_card_notes(run_end=True)
            except Exception:  # noqa: BLE001
                logger.debug("progress_edits.orphan_close_failed", exc_info=True)
        # Safety-net: delete any outline messages not already cleaned up
        # (e.g. run cancelled while outline is visible).
        # Also remove from the module-level registry to avoid stale entries.
        stale_sessions = [
            sid
            for sid, (_, refs) in _OUTLINE_REGISTRY.items()
            if refs is self._outline_refs
        ]
        for sid in stale_sessions:
            _OUTLINE_REGISTRY.pop(sid, None)
            _OUTLINE_REGISTRY_TS.pop(sid, None)  # #203: keep ts map in sync
        for ref in self._outline_refs:
            try:
                with message_kind("outline"):
                    await self.transport.delete(ref=ref)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "ephemeral.outline_delete.failed",
                    chat_id=self.channel_id,
                    message_id=ref.message_id,
                    error=str(exc),
                    error_type=exc.__class__.__name__,
                )
        self._outline_refs.clear()
        # Drain messages registered by callback handlers (e.g. approve/deny feedback).
        if self.progress_ref is not None:
            await self.delete_notes(self.progress_ref.message_id, run_end=True)
        # Note: unregister_progress() is called AFTER send_result_message()
        # in handle_message(), not here, to avoid an orphan window.


@dataclass(frozen=True, slots=True)
class ProgressMessageState:
    ref: MessageRef | None
    last_rendered: RenderedMessage | None
    # #1029: no ``ref``, yet Telegram may have posted the message (the
    # response was lost twice). The caller must not keep sending more.
    unconfirmed: bool = False


def _pop_unconfirmed_send(transport: Transport, channel_id: ChannelId) -> bool:
    """#1029: did the transport's latest failed send to the channel end with
    its delivery unknown? Transports that can't tell answer False."""
    pop = getattr(transport, "pop_unconfirmed_send", None)
    return bool(pop(channel_id)) if callable(pop) else False


async def send_initial_progress(
    cfg: ExecBridgeConfig,
    *,
    channel_id: ChannelId,
    reply_to: MessageRef,
    label: str,
    tracker: ProgressTracker,
    progress_ref: MessageRef | None = None,
    resume_formatter: Callable[[ResumeToken], str] | None = None,
    context_line: str | None = None,
    thread_id: ThreadId | None = None,
    trigger: str | None = None,
    followup_progress: bool = False,
    presenter: Presenter | None = None,
) -> ProgressMessageState:
    last_rendered: RenderedMessage | None = None

    state = _card_snapshot(
        tracker,
        resume_formatter=resume_formatter,
        context_line=context_line,
        meta_formatter=None,
    )
    initial_rendered = (presenter or cfg.presenter).render_progress(
        state,
        elapsed_s=0.0,
        label=label,
    )
    kind = "progress" if progress_ref is None else "starting_card"  # #1921
    unconfirmed = False
    # #1029: a send whose response was lost may or may not have been posted,
    # and its message id is gone either way. Send once more so the run has a
    # progress message it can edit, finalise and be cancelled from; a second
    # lost response ends it there, so copies never pile up. A send that
    # certainly failed is not repeated.
    for attempt in range(2):
        with message_kind("followup_progress" if followup_progress else kind):
            sent_ref, _ = await _send_or_edit_message(
                cfg.transport,
                channel_id=channel_id,
                message=initial_rendered,
                edit_ref=progress_ref,
                reply_to=reply_to,
                notify=False,
                replace_ref=progress_ref,
                thread_id=thread_id,
            )
        unconfirmed = sent_ref is None and _pop_unconfirmed_send(
            cfg.transport, channel_id
        )
        if not unconfirmed:
            break
        logger.warning(
            "progress.send.unconfirmed",
            channel_id=channel_id,
            attempt=attempt + 1,
            resend=attempt == 0,
        )
    if sent_ref is not None:
        last_rendered = initial_rendered
        logger.debug(
            "progress.sent",
            channel_id=sent_ref.channel_id,
            message_id=sent_ref.message_id,
        )
        if _PROGRESS_PERSISTENCE_PATH is not None:
            from .telegram.progress_persistence import register_progress

            session_key = f"{channel_id}:{sent_ref.message_id}"
            register_progress(
                _PROGRESS_PERSISTENCE_PATH,
                session_key,
                int(channel_id),
                int(sent_ref.message_id),
                trigger=trigger,  # #1515
            )

    return ProgressMessageState(
        ref=sent_ref,
        last_rendered=last_rendered,
        unconfirmed=unconfirmed,
    )


@dataclass(slots=True)
class RunOutcome:
    cancelled: bool = False
    completed: CompletedEvent | None = None
    resume: ResumeToken | None = None
    # #905: ``completed``'s #572 stream-idle class, captured as it is
    # consumed. The engine state's copy is rewritten by every later result,
    # so a live session's wake turn would otherwise mask the run's own.
    stream_idle_class: str | None = None
    # #1915: the engine wasn't launched; prepare the run again in this mode.
    stricter: arrival_mode.StricterMode | None = None
    # #1980: a stop paused the engine's goal (Codex). None: there was none; False:
    # try again once the process is gone.
    goal_paused: bool | None = None


#: #614/#618: the bound on the shielded early final delivery (#591). 60 s,
#: not less — a 4-chunk final under group-chat outbox pacing takes 15 s+.
#: #991: the steps that follow the delivery (``on_delivered``) get the same
#: bound again, in their own scope.
_EARLY_DELIVERY_TIMEOUT_S = 60.0
# #1319: how long an approval push's landing is awaited past a cancel.
_NOTIFY_LANDING_TIMEOUT_S = 60.0
# #1716: how long the "queued" → "starting" card may hold back repaints, the
# final or a cancel.
_STARTING_CARD_TIMEOUT_S = 60.0


# #845: after a native interrupt ended the turn, how long /cancel lets the
# engine process exit by itself before the cancel scope tears it down.
_INTERRUPTED_EXIT_WAIT_S = 5.0
# /cancel or /new on an idle live session: how long its CLI gets to exit (SIGINT,
# then SIGTERM) before the run is torn down.
_LIVE_CLOSE_WAIT_S = 20.0

# #1125: the card of a trigger run stopped at its ``max_elapsed_s``.
_TIME_LIMIT_LABEL = "`stopped: time limit`"
_TIME_LIMIT_FOOTER = (
    "\N{STOPWATCH}\N{VARIATION SELECTOR-16} Stopped at this trigger's time "
    "limit (max_elapsed_s)"
)

# #1125: engines that enforce a trigger's ``max_elapsed_s`` themselves
# (Antigravity's ``--print-timeout``) get the bridge's timer this much later,
# as a backstop for an engine that doesn't stop.
_NATIVE_ELAPSED_ENGINES: frozenset[str] = frozenset({"antigravity"})
_NATIVE_ELAPSED_BACKSTOP_S = 30.0


def outbox_has_files(
    cfg: ExecBridgeConfig, since: float | None = None, outbox_subdir: str = ""
) -> bool:
    """#1220: an outbox entry this run would deliver (or report as skipped)
    keeps a quiet run posting. Uses delivery's own scan, so Untether's
    ``.skipped`` graveyard and files older than *since* don't count."""
    oc = _load_outbox_settings(cfg)
    if cfg.send_file is None or oc is None:
        return False
    from .telegram.outbox_delivery import _OUTBOX_FRESH_GRACE_S, classify_outbox
    from .utils.paths import get_run_base_dir

    run_root = get_run_base_dir()
    if run_root is None:
        return False
    send_after = (
        since - _OUTBOX_FRESH_GRACE_S
        if since is not None and getattr(oc, "outbox_stale_policy", "archive") != "send"
        else None
    )
    try:
        scan = classify_outbox(
            run_root,
            outbox_dir=_join_outbox(oc.outbox_dir, outbox_subdir),
            deny_globs=(),  # a denied file still gets a notice: count it
            max_download_bytes=1 << 62,
            max_files=1 << 30,
            send_after=send_after,
        )
    except OSError:
        return False
    return bool(scan.files or scan.skipped)


#: #1220: the journal keeps at most this much of a quiet run's sentinel line.
_QUIET_LINE_MAX = 200


def quiet_end_line(answer: str | None, sentinel: str) -> str | None:
    """#1220: the answer's first non-blank line (stripped, at most 200
    characters) when it starts with *sentinel*, else None."""
    for line in (answer or "").splitlines():
        stripped = line.strip()
        if stripped:
            return stripped[:_QUIET_LINE_MAX] if stripped.startswith(sentinel) else None
    return None


def trigger_journal_outcome(
    usage: Mapping[str, Any] | None, *, ok: bool | None, stop_reason: str | None
) -> str:
    """#1123/#1125: a trigger run's journal ``outcome`` from its first result.

    ``max_elapsed`` (the bridge's time limit, or agy's ``--print-timeout``),
    ``max_turns`` / ``max_budget`` (Claude's ``error_max_turns`` /
    ``error_max_budget_usd`` result subtypes), ``cancelled`` (an interrupted
    turn), else ``ok`` / ``error``.
    """
    from .schemas.claude import CLAUDE_ABORTED_TERMINAL_REASONS

    usage = usage or {}
    if stop_reason == "max_elapsed" or usage.get("limit") == "max_elapsed":
        return "max_elapsed"
    subtype = usage.get("subtype")
    if subtype == "error_max_turns":
        return "max_turns"
    if subtype == "error_max_budget_usd":
        return "max_budget"
    if usage.get("terminal_reason") in CLAUDE_ABORTED_TERMINAL_REASONS:
        return "cancelled"
    return "ok" if ok else "error"


def trigger_elapsed_limit(engine: str, context: RunContext | None) -> float | None:
    """#1125: seconds after which the bridge stops a trigger run, or None.

    A Claude limit above ``[watchdog] live_session_max_s`` is clamped to it
    (the session can't outlive that cap anyway) with a WARN.
    """
    limit = context.max_elapsed_s if context is not None else None
    if limit is None:
        return None
    if engine in _NATIVE_ELAPSED_ENGINES:
        return float(limit) + _NATIVE_ELAPSED_BACKSTOP_S
    if engine == "claude":
        cap = getattr(_load_watchdog_settings(), "live_session_max_s", None)
        if isinstance(cap, (int, float)) and limit > cap:
            logger.warning(
                "trigger.max_elapsed.clamped",
                trigger=context.trigger_source if context else None,
                max_elapsed_s=limit,
                live_session_max_s=cap,
            )
            return float(cap)
    return float(limit)


async def run_runner_with_cancel(
    runner: Runner,
    *,
    prompt: str,
    resume_token: ResumeToken | None,
    edits: ProgressEdits,
    running_task: RunningTask | None,
    on_thread_known: Callable[[ResumeToken, anyio.Event], Awaitable[None]] | None,
    channel_id: ChannelId = 0,
    on_completed: Callable[[CompletedEvent, RunOutcome], Awaitable[None]] | None = None,
    turn_router: FollowupTurnRouter | None = None,
    deliver_error_early: Callable[[CompletedEvent, RunOutcome], bool] | None = None,
    on_started: Callable[[ResumeToken], None] | None = None,
    on_delivered: Callable[[CompletedEvent, RunOutcome], Awaitable[None]] | None = None,
    run_since: float | None = None,
    on_spawn: Callable[[bool], None] | None = None,
) -> RunOutcome:
    """``run_since``: wall-clock dispatch time (``outbox_since``); a trigger's
    time limit counts from it across recovery re-entries (#1412).
    ``on_spawn``: see ``handle_message``."""
    outcome = RunOutcome()
    if running_task is not None and running_task.cancel_requested.is_set():
        # #1082: /cancel (or /new) arrived while the run was starting — its
        # progress message was still being sent. Never spawn the engine; the
        # caller renders the usual cancelled card, naming the session.
        logger.info(
            "handle.cancelled_before_start",
            channel_id=channel_id,
            engine=runner.engine,
            resume=resume_token.value if resume_token else None,
        )
        outcome.cancelled = True
        outcome.resume = resume_token
        if _engine_hook(runner, "pause_goal") is not None:
            outcome.goal_paused = False  # #1980: of the session it would resume
        if on_spawn is not None:
            on_spawn(False)
        return outcome
    if on_spawn is not None:
        on_spawn(True)
    start_time = time.monotonic()
    runner_finished = anyio.Event()
    # #510: this run's own stream + pid. The runner instance is shared
    # across chats, so ``runner.current_stream`` / ``runner.last_pid`` are
    # "latest spawn in ANY chat" and must never be read here. The handle is
    # bound to the context BEFORE the task group starts so ``run_runner``
    # (which iterates the generator, i.e. executes ``run_impl``) inherits it.
    stream_handle = RunStreamHandle()
    stream_token = set_run_stream_handle(stream_handle)
    stop_token = RUN_STOP.set(running_task and running_task.cancel_requested)
    # #1789: not only ``outcome.resume``, which a later event can change.
    export_running: set[ResumeToken] = set()

    def bind_run_stream() -> None:
        """Bind edits to this run's published stream/pid. Idempotent, so a
        supplementary ``StartedEvent`` (e.g. Claude's per-result
        ``meta={"complete": ...}``) can never rebind to another chat."""
        if stream_handle.stream is not None:
            edits.stream = stream_handle.stream
        if isinstance(stream_handle.pid, int):
            edits.pid = stream_handle.pid

    try:
        async with anyio.create_task_group() as tg:
            # #1732: set while run_runner hands an answer to Telegram, when a
            # cancel can't reach the engine (or would lose that answer).
            delivering: anyio.Event | None = None
            stopping = False

            async def run_runner() -> None:
                nonlocal delivering
                events = _with_compaction_counts(
                    runner.run(prompt, resume_token),
                    engine=runner.engine,
                    resume=resume_token,
                )
                try:
                    async for evt in events:
                        _log_runner_event(evt)
                        _consume_absorbed_anchor(evt)
                        # #776: follow-up turns of a live session get their
                        # own messages; the run's progress/final stay put.
                        if isinstance(evt, TurnEvent):
                            # #811: the run-level monitor's live-idle clock.
                            edits.note_turn_boundary(evt.phase)
                            # #418: every turn of the session is exported,
                            # not just the run's first.
                            _record_export_event(
                                evt,
                                outcome.resume or evt.resume,
                                channel_id=channel_id,
                            )
                            if turn_router is not None:
                                delivering = anyio.Event()
                                await turn_router.on_turn(evt)
                                delivering.set()
                                if stopping:
                                    break
                            continue
                        if turn_router is not None and turn_router.active:
                            _record_export_event(
                                evt, outcome.resume, channel_id=channel_id
                            )
                            await turn_router.on_event(evt)
                            continue
                        if isinstance(evt, StartedEvent):
                            if resume_token is None and outcome.resume is None:
                                _note_new_session(runner.engine, evt.resume.value)
                            if channel_id:
                                from .utils.paths import get_run_thread_id

                                record_session_owner(  # #1591
                                    runner.engine,
                                    evt.resume.value,
                                    int(channel_id),
                                    get_run_thread_id(),
                                )
                            outcome.resume = evt.resume
                            export_running.add(evt.resume)
                            _note_export_running(evt.resume, True, channel_id)
                            bind_run_context(
                                resume=evt.resume.value,
                                session_id=evt.resume.value,
                            )
                            # Thread PID and stream to ProgressEdits
                            if evt.meta:
                                pid = evt.meta.get("pid")
                                if isinstance(pid, int):
                                    edits.pid = pid
                            bind_run_stream()
                            if on_started is not None:
                                try:
                                    on_started(evt.resume)
                                except Exception:  # noqa: BLE001
                                    logger.debug(
                                        "handle.on_started_failed", exc_info=True
                                    )
                            if running_task is not None and running_task.resume is None:
                                running_task.resume = evt.resume
                                try:
                                    if on_thread_known is not None:
                                        await on_thread_known(
                                            evt.resume, running_task.session_free
                                        )
                                finally:
                                    running_task.resume_ready.set()
                        elif isinstance(evt, CompletedEvent):
                            first_completed = outcome.completed is None
                            outcome.resume = evt.resume or outcome.resume
                            outcome.completed = evt
                            # #905: the runner set this result's class just
                            # before yielding it and is suspended at the
                            # yield, so this read belongs to ``evt``.
                            run_stream = (
                                stream_handle.stream
                                if stream_handle.stream is not None
                                else edits.stream
                            )
                            outcome.stream_idle_class = getattr(
                                getattr(run_stream, "engine_state", None),
                                "stream_idle_class",
                                None,
                            )
                            # #591: deliver the final answer NOW — the run
                            # generator may not return for up to the full
                            # post-result limbo window (MCP children holding
                            # the subprocess open), and the answer already
                            # exists. Only genuine successful results
                            # (ok=True) qualify: synthesized stream-end
                            # errors must keep riding the post-return path
                            # so auto-continue / error formatting still see
                            # them first. Failures here leave the run
                            # untouched — the post-return path retries.
                            # #900: an errored result also qualifies when
                            # ``deliver_error_early`` says no post-return
                            # recovery would act on it (a live session
                            # would otherwise hold it until it closes,
                            # while wake finals overtake it).
                            if (
                                on_completed is not None
                                and first_completed
                                and (
                                    evt.ok is True
                                    or (
                                        evt.ok is False
                                        and deliver_error_early is not None
                                        and deliver_error_early(evt, outcome)
                                    )
                                )
                            ):
                                edits.note_final(evt)
                                _record_export_event(
                                    evt, outcome.resume, channel_id=channel_id
                                )
                                handed_over = False
                                delivering = anyio.Event()
                                try:
                                    # #614: shield the delivery — a /cancel
                                    # landing mid-send would otherwise cancel
                                    # this await AFTER the message hit the
                                    # wire but BEFORE final_delivery["sent"]
                                    # was recorded, so handle_message would
                                    # render a spurious "cancelled" message
                                    # on top of the delivered answer. Bounded
                                    # so a wedged transport can't hold the
                                    # cancel hostage. #618: 60s, not less —
                                    # a 4-chunk final under group-chat outbox
                                    # pacing takes 15s+ on its own, and a
                                    # timeout that fires between the last
                                    # chunk and the sent-flag re-creates the
                                    # spurious-cancelled artifact.
                                    with anyio.move_on_after(
                                        _EARLY_DELIVERY_TIMEOUT_S, shield=True
                                    ) as delivery_scope:
                                        await on_completed(evt, outcome)
                                    handed_over = True
                                    if delivery_scope.cancelled_caught:
                                        # #928: was silent — a send that
                                        # landed then stalled (e.g. on the
                                        # replace-delete) looked undelivered.
                                        logger.warning(
                                            "final.early_delivery_timeout",
                                            timeout_s=_EARLY_DELIVERY_TIMEOUT_S,
                                        )
                                except Exception:  # noqa: BLE001
                                    logger.warning(
                                        "final.early_delivery_failed",
                                        exc_info=True,
                                    )
                                # #991: what follows the answer runs in its
                                # own scope, so a delivery that used up its
                                # bound no longer takes these steps with it.
                                # Skipped only when the delivery raised (the
                                # post-return path owns that retry). Shielded
                                # and bounded like the delivery: a /cancel
                                # waits for it and is then acted on as usual.
                                if handed_over and on_delivered is not None:
                                    try:
                                        with anyio.move_on_after(
                                            _EARLY_DELIVERY_TIMEOUT_S, shield=True
                                        ) as after_scope:
                                            await on_delivered(evt, outcome)
                                        if after_scope.cancelled_caught:
                                            logger.warning(
                                                "final.post_delivery_timeout",
                                                timeout_s=_EARLY_DELIVERY_TIMEOUT_S,
                                            )
                                    except Exception:  # noqa: BLE001
                                        logger.warning(
                                            "final.post_delivery_failed",
                                            exc_info=True,
                                        )
                                delivering.set()
                                if stopping:
                                    break
                                continue
                        # A3: Record events for /export
                        _record_export_event(evt, outcome.resume, channel_id=channel_id)
                        await edits.on_event(evt)
                except arrival_mode.StricterMode as change:
                    outcome.stricter = change
                finally:
                    # #614: close the runner generator in THIS task. When the
                    # async-for is abandoned mid-body (e.g. a cancel lands
                    # while a Telegram send is stalled), the generator is
                    # left suspended at a yield and would be finalized later
                    # by the event loop's async-generator hook in a DIFFERENT
                    # task — and run_impl's anyio task group then raises
                    # "Attempted to exit cancel scope in a different task
                    # than it was entered in". The base runner's wrappers
                    # close run_impl with ``aclosing`` so this reaches it.
                    try:
                        await _close_runner_events(events)
                    finally:
                        runner_finished.set()
                    tg.cancel_scope.cancel()

            async def elapsed_deadline(task: RunningTask, limit_s: float) -> None:
                """#1125: a trigger's ``max_elapsed_s`` — stop the run through
                the /cancel path below, marked as a time-limit stop. #1412:
                counted from the dispatch, so a recovery re-entry (auto-continue,
                resend, retry) doesn't restart it. Both sides are wall clock."""
                spent = time.time() - run_since if run_since is not None else 0.0
                await anyio.sleep(max(0.0, limit_s - max(0.0, spent)))
                if task.cancel_requested.is_set():
                    return
                task.stop_reason = "max_elapsed"
                # #1412: closing an answered session with nothing in flight is
                # routine; stopping work is what deserves the WARNING.
                idle = running_task_is_idle_after_result(task)
                task.stopped_idle = idle
                (logger.info if idle else logger.warning)(
                    "trigger.max_elapsed.reached",
                    trigger=task.context.trigger_source if task.context else None,
                    run_id=task.context.run_id if task.context else None,
                    engine=runner.engine,
                    limit_s=limit_s,
                    live_idle=running_task_is_live_idle(task),
                    idle=idle,
                )
                task.cancel_requested.set()

            async def wait_cancel(task: RunningTask) -> None:
                await task.cancel_requested.wait()
                outcome.cancelled = True
                time_limit = task.stop_reason == "max_elapsed"
                # #977: the engine's live-session backend (None: the engine
                # keeps no process live, so there is nothing to close).
                live = (
                    live_backend(task.resume.engine)
                    if task.resume is not None
                    else None
                )
                if task.resume is not None and live is not None:
                    # #775: no steer may land in a run being cancelled — it
                    # would be killed with the process. Later messages fall
                    # back to the queue path (and --resume). #1733: a
                    # /continue waits for this process from here on.
                    await live.close_steer_window(task.resume.value, "cancel")
                pause_goal = _engine_hook(runner, "pause_goal")
                session = task.resume or _session_token(resume_token)
                if session is not None and pause_goal is not None:
                    # #1980: first, or its next turn starts at the interrupt. The
                    # run may end meanwhile: then it's asked once more after that.
                    outcome.goal_paused = False
                    outcome.goal_paused = await pause_goal(session.value)
                # #845: a turn waiting on an approval ends through the CLI's
                # native interrupt (no further model call); a live session is
                # then idle and closes cleanly just below.
                # #1125: a time-limit stop interrupts the turn natively even
                # with nothing pending (no further model call, session kept).
                interrupted = (
                    task.resume is not None
                    and live is not None
                    and not running_task_is_live_idle(task)
                    and await live.interrupt_pending_turn(
                        task.resume.value, any_turn=time_limit
                    )
                )

                def must_stop() -> bool:
                    # #1732, #1765: a follow-up written but not started counts
                    # as an active turn: closing stdin would let it run until
                    # the close grace cut it off. After /new so does a turn
                    # that opens while the close is finishing.
                    return (
                        task.resume is not None
                        and live is not None
                        and (
                            live.followup_unstarted(task.resume.value)
                            or (
                                task.reset.is_set()
                                and not running_task_is_live_idle(task)
                            )
                        )
                    )

                async def finish_delivery(delivered: anyio.Event) -> None:
                    # #1732: an answer on its way out still arrives. The next
                    # turn's tools may be running meanwhile, so its process is
                    # stopped now; closed first, so that the exit counts as
                    # Untether's and not as a crash (#1001).
                    nonlocal stopping
                    stopping = True
                    state = getattr(edits.stream, "engine_state", None)
                    if (
                        live is not None
                        and task.resume is not None
                        and stream_handle.pid is not None
                        and getattr(state, "live_mode", False)
                        and (must_stop() or not running_task_is_live_idle(task))
                    ):
                        from .utils.subprocess import signal_pid_group

                        with anyio.move_on_after(1):
                            await live.close(task.resume.value, "cancel")
                        signal_pid_group(stream_handle.pid, _signal.SIGTERM)
                    elif (
                        edits.stream is not None
                        and edits.stream.starts_own_turns
                        and not edits.stream.stdout_eof
                        and stream_handle.pid is not None
                    ):
                        # #1746: Codex exec may be on a goal's next turn, or
                        # about to start it, before its lines get here.
                        from .utils.subprocess import signal_pid_group

                        signal_pid_group(stream_handle.pid, _signal.SIGTERM)
                    with anyio.move_on_after(_EARLY_DELIVERY_TIMEOUT_S):
                        await delivered.wait()

                # #776: /cancel (or /new) on a live session that is only
                # holding between turns closes it: background work is stopped
                # and the CLI exits cleanly (no SIGTERM, nothing
                # quarantined). An active turn is still killed as before.
                if (
                    running_task_is_live_idle(task)
                    and not must_stop()
                    and task.resume is not None
                    and live is not None
                    and await live.close(
                        task.resume.value,
                        "max_elapsed" if time_limit else "cancel",
                        notice=True,
                        # A turn that opened just now is killed below.
                        only_if_idle=True,
                    )
                ):
                    with anyio.move_on_after(_LIVE_CLOSE_WAIT_S):
                        async with anyio.create_task_group() as closing:

                            async def stop_on_reset() -> None:
                                # /new while /cancel's close is finishing.
                                await task.reset.wait()
                                if must_stop():
                                    closing.cancel_scope.cancel()

                            closing.start_soon(stop_on_reset)
                            await runner_finished.wait()
                            closing.cancel_scope.cancel()
                elif interrupted and not must_stop():
                    # The turn is over (an errored first result closes its
                    # own stdin): let the CLI exit before falling back.
                    with anyio.move_on_after(_INTERRUPTED_EXIT_WAIT_S):
                        await runner_finished.wait()
                if delivering is not None and not delivering.is_set():
                    await finish_delivery(delivering)
                tg.cancel_scope.cancel()

            async def thread_pid() -> None:
                """Bind this run's PID + stream as soon as the runner publishes
                them at spawn — before any StartedEvent, so stall diagnostics
                aren't blind when a run never gets that far (#593). Bounded:
                runners that never publish leave edits unbound (#510)."""
                with anyio.move_on_after(5):
                    await stream_handle.ready.wait()
                    bind_run_stream()

            tg.start_soon(run_runner)
            tg.start_soon(thread_pid)
            if (watch := _engine_hook(runner, "watch_goal_mode")) is not None:
                tg.start_soon(watch, stream_handle)  # #1981
            if running_task is not None:
                edits.cancel_event = running_task.cancel_requested
                tg.start_soon(wait_cancel, running_task)
                limit_s = trigger_elapsed_limit(runner.engine, running_task.context)
                if limit_s is not None:
                    tg.start_soon(elapsed_deadline, running_task, limit_s)
    except BaseExceptionGroup as eg:
        # Unwrap ExceptionGroup from anyio TaskGroup so callers' `except Exception`
        # handlers can catch the real error.  Filter out cancellation exceptions
        # (normal TaskGroup shutdown) and re-raise the first real exception.
        cancel_exc = anyio.get_cancelled_exc_class()
        non_cancelled = [
            exc
            for exc in _flatten_exception_group(eg)
            if not isinstance(exc, cancel_exc)
        ]
        if non_cancelled:
            raise non_cancelled[0] from eg
    finally:
        reset_run_stream_handle(stream_token)
        RUN_STOP.reset(stop_token)
        for started in export_running:
            _note_export_running(started, False, channel_id)

    if outcome.stricter is not None and not outcome.cancelled:
        return outcome  # #1915: no session to sum up

    if outcome.cancelled:
        _record_cancelled_tokens(
            runner.engine,
            outcome.resume,
            edits.stream,
            resumed=resume_token is not None or outcome.completed is not None,
        )

    # Session completion summary
    duration = time.monotonic() - start_time
    event_count = edits.stream.event_count if edits.stream else 0
    # #333 Task 4b: render the per-reason suppression counter as a stable
    # comma-separated string (e.g. ``expected_wait:4,post_result:3``) so
    # log audits can grep without parsing nested JSON.
    suppression_counts = getattr(edits.stream, "stall_suppression_counts", None) or {}
    suppression_summary = ",".join(
        f"{k}:{v}" for k, v in sorted(suppression_counts.items())
    )
    summary_ok = outcome.completed.ok if outcome.completed else None
    # #1001: a live session whose process died between turns without a close
    # by Untether did not end cleanly, whatever its first result said.
    exit_cause = getattr(
        getattr(edits.stream, "engine_state", None), "live_exit_cause", None
    )
    exit_fields: dict[str, Any] = {}
    if isinstance(exit_cause, str):
        summary_ok = False
        exit_fields["exit_cause"] = exit_cause
    logger.info(
        "session.summary",
        session_id=outcome.resume.value if outcome.resume else None,
        engine=runner.engine,
        duration_seconds=round(duration, 1),
        event_count=event_count,
        stall_warnings=edits._total_stall_warn_count,
        # #494: subprocess-health canary, separate from user-facing stall_warnings
        liveness_stalls=edits.stream.liveness_stalls if edits.stream else 0,
        peak_idle_seconds=round(edits._peak_idle, 1),
        # #787: live-session holds between turns, reported apart from
        # peak_idle so the stall metric isn't inflated by by-design waits.
        peak_live_idle_seconds=round(edits._peak_live_idle, 1),
        last_event_type=edits.stream.last_event_type if edits.stream else None,
        # #716: `last_event_type` alone cannot answer "did this run reach its
        # result?" — a trailing frame overwrites it. Logging the latch makes
        # `session.summary` self-describing for log-side auditing, so a
        # `last_event_type=user` line can be read as healthy-with-trailing-
        # frame rather than as a stuck-after-tool_result candidate.
        saw_result=bool(getattr(edits.stream, "saw_result", False))
        if edits.stream
        else False,
        cancelled=outcome.cancelled,
        ok=summary_ok,
        **exit_fields,
        # #776: turns delivered after the run's own result (live session).
        followup_turns=turn_router.turns_delivered if turn_router else 0,
        stall_suppressions=suppression_summary,
        # #684: requests flagged by the detect-only unanswerable canary.
        unanswerable_control_requests=len(edits._unanswerable_warned),
        # #929: standalone approval messages sent (incl. re-posts).
        approval_surfaces=getattr(
            getattr(edits, "orphan_approvals", None), "sent_total", 0
        ),
        # #695: both events carry the model so a single grep over either
        # answers "which model ran this session?".
        **_model_log_fields(edits.tracker.meta),
        **_hook_summary_fields(edits.stream),
    )
    if event_count == 0 and not outcome.cancelled:
        # #1047: a refusal answered before anything was meant to start has
        # no events by design — INFO, with the reason, not a WARNING.
        # #1082: so is a refused invalid session/model id (the user's input).
        info_block = prespawn_blocked_reason(
            outcome.completed.usage if outcome.completed else None
        )
        if info_block in _INFO_PRESPAWN_BLOCKS:
            logger.info(
                "session.summary.no_events",
                session_id=outcome.resume.value if outcome.resume else None,
                engine=runner.engine,
                duration_seconds=round(duration, 1),
                prespawn_blocked=info_block,
            )
        else:
            # #1084: the other pre-spawn refusals stay WARNING — a held
            # schedule (``config_changed``), RAM or concurrency refusal is
            # something the operator should see — but carry the reason, so
            # the line says why nothing ran.
            logger.warning(
                "session.summary.no_events",
                session_id=outcome.resume.value if outcome.resume else None,
                engine=runner.engine,
                duration_seconds=round(duration, 1),
                **({"prespawn_blocked": info_block} if info_block else {}),
            )

    return outcome


def _hook_summary_fields(stream: Any) -> dict[str, Any]:
    """#812: ``hooks_started`` for engines that track hook lifecycle frames
    (Claude with ``--include-hook-events``); #928: ``no_query_results``
    (the CLI's empty no-query results absorbed). Absent for the rest."""
    engine_state = getattr(stream, "engine_state", None)
    fields: dict[str, Any] = {}
    for key in ("hooks_started", "no_query_results"):
        value = getattr(engine_state, key, None)
        if isinstance(value, int) and not isinstance(value, bool):
            fields[key] = value
    return fields


def _session_token(token: ResumeToken | None) -> ResumeToken | None:
    """*token* when it names a session — not ``/continue``'s (#1084)."""
    return token if token is not None and not token.is_continue else None


def sync_resume_token(
    tracker: ProgressTracker, resume: ResumeToken | None
) -> ResumeToken | None:
    resume = resume or tracker.resume
    tracker.set_resume(resume)
    return resume


async def send_result_message(
    cfg: ExecBridgeConfig,
    *,
    channel_id: ChannelId,
    reply_to: MessageRef,
    progress_ref: MessageRef | None,
    message: RenderedMessage,
    notify: bool,
    edit_ref: MessageRef | None,
    replace_ref: MessageRef | None = None,
    delete_tag: str = "final",
    thread_id: ThreadId | None = None,
) -> MessageRef | None:
    """Send (or edit in) a final; returns its message ref (#890), or None
    when the transport delivered nothing."""
    with message_kind("final"):
        final_msg, edited = await _send_or_edit_message(
            cfg.transport,
            channel_id=channel_id,
            message=message,
            edit_ref=edit_ref,
            reply_to=reply_to,
            notify=notify,
            replace_ref=replace_ref,
            thread_id=thread_id,
        )
    if final_msg is None:
        return None
    if (
        progress_ref is not None
        and (edit_ref is None or not edited)
        and replace_ref is None
    ):
        logger.debug(
            "transport.delete_message",
            channel_id=progress_ref.channel_id,
            message_id=progress_ref.message_id,
            tag=delete_tag,
        )
        with message_kind("progress"):
            await cfg.transport.delete(ref=progress_ref)
    return final_msg


# #1719: the body of a successful run that sent no final text.
_NO_FINAL_TEXT = "Finished without a final message."

# #1166: the run's progress card after its final send came back empty.
_FINAL_UNCONFIRMED_NOTICE = (
    "\N{WARNING SIGN} Telegram didn't confirm that the reply arrived. If it "
    "isn't below this message, reply here to ask for it again."
)
_FINAL_FAILED_NOTICE = (
    "\N{WARNING SIGN} The reply couldn't be sent to Telegram. Reply here to "
    "ask for it again."
)


async def finalise_progress_after_lost_final(
    cfg: ExecBridgeConfig,
    *,
    channel_id: ChannelId,
    progress_ref: MessageRef,
    presenter: Presenter,
    state: ProgressState,
    elapsed_s: float,
    status: str,
    unconfirmed: bool | None = None,
) -> bool:
    """#1166: finish the progress card in place when the final's send
    returned nothing, so a finished run never keeps a live cancel button.

    The final's ``sendMessage`` either failed or lost its response (#1029:
    Telegram may have posted it all the same, and a send can't be repeated
    or looked up). Deleting the card would leave the user with nothing if
    the final is really missing, and resending could post it twice. So the
    card gets the final's header and footer (status, resume line) with a
    one-line notice instead of the answer, and no keyboard — an idempotent
    edit. Returns whether the edit landed.
    """
    if unconfirmed is None:
        unconfirmed = _pop_unconfirmed_send(cfg.transport, channel_id)
    rendered = presenter.render_final(
        state,
        elapsed_s=elapsed_s,
        status=status,
        answer=_FINAL_UNCONFIRMED_NOTICE if unconfirmed else _FINAL_FAILED_NOTICE,
    )
    # A short notice is one message; never send follow-up chunks from here.
    extra = {k: v for k, v in rendered.extra.items() if k != "followups"}
    extra.setdefault("reply_markup", {"inline_keyboard": []})
    edited: MessageRef | None = None
    try:
        # Kind "final": no later edit replaces this one (#1832).
        with message_kind("final"):
            edited = await cfg.transport.edit(
                ref=progress_ref,
                message=RenderedMessage(text=rendered.text, extra=extra),
            )
    except Exception:  # noqa: BLE001 — never fail the run after its final
        logger.debug("final.progress_finalise_failed", exc_info=True)
    logger.warning(
        "final.send_unconfirmed" if unconfirmed else "final.send_failed",
        channel_id=channel_id,
        progress_message_id=progress_ref.message_id,
        progress_finalised=edited is not None,
    )
    return edited is not None


def unique_running_tasks(
    running_tasks: Mapping[MessageRef, RunningTask],
) -> list[tuple[MessageRef, RunningTask]]:
    """One entry per run (#776): a live run is registered under its progress
    message *and* each follow-up turn's message, so counting keys over-counts."""
    seen: set[int] = set()
    out: list[tuple[MessageRef, RunningTask]] = []
    for ref, task in running_tasks.items():
        if id(task) in seen:
            continue
        seen.add(id(task))
        out.append((ref, task))
    return out


def running_task_is_live_idle(task: Any) -> bool:
    """True when the run is a live session sitting between turns — it
    is holding for background work or a follow-up, not doing work (#776)."""
    stream = getattr(getattr(task, "edits", None), "stream", None)
    engine_state = getattr(stream, "engine_state", None)
    if engine_state is None or not getattr(engine_state, "live_mode", False):
        return False
    return bool(getattr(engine_state, "completed_turns", 0)) and not getattr(
        engine_state, "turn_open", True
    )


def running_task_shows_progress(task: Any, ref: MessageRef) -> bool:
    """#904: True while ``ref`` (a ``running_tasks`` key) still shows the
    run's progress render rather than a final.

    The run's first progress message is edited into (or replaced by) its
    final once delivered — ``_finalizing`` — yet a live session keeps it
    mapped between turns. Per-turn progress messages are unmapped as soon as
    their turn closes, so while mapped they are progress."""
    edits = getattr(task, "edits", None)
    first_ref = getattr(edits, "progress_ref", None)
    shows_final = (
        first_ref is not None
        and first_ref.channel_id == ref.channel_id
        and first_ref.message_id == ref.message_id
        and bool(getattr(edits, "_finalizing", False))
    )
    return not shows_final


def running_task_is_delivered_teardown(task: Any) -> bool:
    """#1176: a run (not a live session) whose final is out while its process
    is still being torn down — nothing the user can see is running."""
    if not getattr(task, "final_sent", False):
        return False
    stream = getattr(getattr(task, "edits", None), "stream", None)
    return not getattr(getattr(stream, "engine_state", None), "live_mode", False)


def running_task_is_idle_after_result(task: Any) -> bool:
    """#895: a live session that has answered and has nothing left in flight
    — between turns, no background task holding it open (#801) and no queued
    follow-up waiting for its turn. Cancelling it only closes the session;
    the user's answer is already delivered (``handle.cancelled_after_delivery``)."""
    if not running_task_is_live_idle(task):
        return False
    engine_state = task.edits.stream.engine_state
    tasks = getattr(engine_state, "tasks", None)
    if isinstance(tasks, dict) and any(
        getattr(t, "holds_session", False) for t in tasks.values()
    ):
        return False
    resume = getattr(task, "resume", None)
    if resume is None:
        return True
    # #1267: a Codex plugin job holding the session is work /cancel stops —
    # the close's "⏹ Stopping …" notice is then the only reply.
    live = live_backend(resume.engine)
    if live is not None and live.holds_background_jobs(resume.value):
        return False
    return all(entry[0] != resume.value for entry in _FOLLOWUP_ANCHORS.values())


async def close_idle_live_sessions(
    running_tasks: Mapping[MessageRef, RunningTask], reason: str
) -> int:
    """Gracefully close every idle live session (drain / restart, #776 D-7)."""
    closed = 0
    for _ref, task in unique_running_tasks(running_tasks):
        if not running_task_is_live_idle(task) or task.resume is None:
            continue
        live = live_backend(task.resume.engine)
        if live is None:
            continue
        # #1765: ``only_if_idle`` also refuses, under the lock a follow-up is
        # written under, a session with one that hasn't started: it would start
        # anyway and be cut off by the close grace.
        if await live.close(task.resume.value, reason, notice=True, only_if_idle=True):
            closed += 1
    return closed


# ── #776 live-session follow-up turns ──────────────────────────────────────

# command_uuid -> (session_id, reply_to, queued placeholder) for follow-ups
# written into a live session (phase 06). The router consumes the anchor when
# the matching turn opens; leftovers are resolved when the run ends.
_FOLLOWUP_ANCHORS: dict[str, tuple[str, MessageRef, MessageRef | None]] = {}


@dataclass(slots=True)
class _InFlightFollowup:
    session_id: str
    settled: anyio.Event = field(default_factory=anyio.Event)
    written: bool | None = None
    # #977: the engine whose live session the writer is writing into.
    engine: str = "claude"


# #921: anchors whose write into the live session is still being decided
# (``inject_when_idle`` waiting for the turn to end, or a steer waiting for
# the lock). The writer owns them until it settles: the run-end sweep must
# not claim one, or a cancel racing a queued follow-up tells the user to
# "send it again" while the scheduler re-dispatches it anyway.
_FOLLOWUP_IN_FLIGHT: dict[str, _InFlightFollowup] = {}
# How long the run-end sweep waits for in-flight writers. The run's process
# has already exited, so a waiting inject sees the session gone on its next
# 0.2 s poll; this is a safety bound, not an expected path.
_FOLLOWUP_SETTLE_S = 2.0


def register_followup_anchor(
    command_uuid: str,
    *,
    session_id: str,
    reply_to: MessageRef,
    placeholder: MessageRef | None,
    in_flight: bool = False,
    engine: str = "claude",
) -> None:
    """``engine`` is the writer's live-session backend (#977); it names the
    log namespace and the registry the run-end settle-wait reports on."""
    _FOLLOWUP_ANCHORS[command_uuid] = (session_id, reply_to, placeholder)
    if in_flight:
        _FOLLOWUP_IN_FLIGHT[command_uuid] = _InFlightFollowup(session_id, engine=engine)


def settle_followup_anchor(command_uuid: str, *, written: bool) -> None:
    """#921: the writer's verdict on an in-flight anchor — call exactly once.

    ``written=False``: the line never reached the session and the message
    falls back (resume / queue path), so nothing is owed — drop the anchor.
    ``written=True``: keep it; the router consumes it when the turn opens,
    or the run-end sweep reports it if the session dies first.
    """
    if not written:
        _FOLLOWUP_ANCHORS.pop(command_uuid, None)
    flight = _FOLLOWUP_IN_FLIGHT.pop(command_uuid, None)
    if flight is not None:
        flight.written = written
        flight.settled.set()


async def _await_in_flight_followups(session_id: str) -> None:
    """#921: give in-flight writers for ``session_id`` up to
    :data:`_FOLLOWUP_SETTLE_S` to settle before the run-end sweep drains."""
    pending = [
        (uuid, flight)
        for uuid, flight in _FOLLOWUP_IN_FLIGHT.items()
        if flight.session_id == session_id
    ]
    if not pending:
        return
    with anyio.move_on_after(_FOLLOWUP_SETTLE_S):
        for _, flight in pending:
            await flight.settled.wait()
    for uuid, flight in pending:
        live = live_backend(flight.engine)
        ns = f"{live.log_ns if live is not None else flight.engine}.live_session"
        if not flight.settled.is_set():
            # Expected when a newer process owns the session id (#816): the
            # writer is waiting on *that* process, whose router takes it.
            logger.info(
                f"{ns}.followup_settle_timeout",
                session_id=session_id,
                command_uuid=uuid,
                live_owner_present=(
                    live is not None and live.get(session_id) is not None
                ),
            )
        elif not flight.written:
            logger.info(
                f"{ns}.followup_requeued",
                session_id=session_id,
                command_uuid=uuid,
            )


def pop_followup_anchor(
    command_uuid: str | None,
) -> tuple[MessageRef, MessageRef | None] | None:
    if not command_uuid:
        return None
    entry = _FOLLOWUP_ANCHORS.pop(command_uuid, None)
    return None if entry is None else (entry[1], entry[2])


def _note_held_mode(
    tracker: ProgressTracker, channel_id: ChannelId, message_id: MessageId
) -> None:
    """#1869: a message's run or turn begins. If the mode it was sent in holds
    it, its card says so."""
    note = arrival_mode.started(cast(int, channel_id), cast(int, message_id))
    if note is not None:
        tracker.note_event(_mode_row(tracker.engine, note))


def _mode_row(engine: str, note: str) -> ActionEvent:
    return EventFactory(engine).action_completed(
        action_id="untether.arrival_mode",
        kind="note",
        title=f"\N{INFORMATION SOURCE}\N{VARIATION SELECTOR-16} {note}",
        ok=True,
    )


def task_behind_card(
    running_tasks: RunningTasks, card: MessageRef
) -> RunningTask | None:
    """The run that a cancel on *card* stops, and nothing else with it.

    #1867: also for a follow-up written into a live session whose turn isn't
    open here yet: its events wait until the answer before it has been sent.
    Only while the engine's own state says that it is the session's next turn,
    or the one it has open already;
    a follow-up still waiting to be written, or one the engine gave up on, has
    an anchor too, and a cancel would hit another turn."""
    if (task := running_tasks.get(card)) is not None:
        return task
    newest_first = [*running_tasks.values()][::-1]  # an older one may be closing
    for task in newest_first:
        if card in task.cancelled_followups:
            return task  # a second tap
    for command_uuid, (session_id, _reply_to, shown) in _FOLLOWUP_ANCHORS.items():
        if shown != card:
            continue
        for task in newest_first:
            if task.resume is None or task.resume.value != session_id:
                continue
            live = live_backend(task.resume.engine)
            if live is not None and live.followup_next(session_id, command_uuid):
                return task
            return None
    return None


def note_card_cancelled(task: RunningTask, card: MessageRef) -> None:
    """*task* is cancelled from *card*: if that is a follow-up's whose turn
    isn't open yet, the run's end closes it."""
    for _session_id, reply_to, shown in _FOLLOWUP_ANCHORS.values():
        if shown == card:
            task.cancelled_followups[card] = reply_to


def _consume_absorbed_anchor(evt: UntetherEvent) -> None:
    """#775: a steered/injected line the CLI folded into an already-running
    turn never opens a turn of its own — drop its anchor so the run-end sweep
    doesn't report it as "not run". Its answer is that turn's answer."""
    if not isinstance(evt, ActionEvent):
        return
    detail = evt.action.detail or {}
    command_uuid = detail.get("absorbed_command_uuid")
    if isinstance(command_uuid, str) and pop_followup_anchor(command_uuid):
        logger.info("live_followup.anchor_absorbed", command_uuid=command_uuid)


def drain_followup_anchors(
    session_id: str,
) -> list[tuple[MessageRef, MessageRef | None]]:
    """Anchors whose follow-up never got a turn (the session ended first).

    #921: anchors still in flight belong to their writer and are skipped."""
    leftovers = [
        (uuid, entry)
        for uuid, entry in _FOLLOWUP_ANCHORS.items()
        if entry[0] == session_id and uuid not in _FOLLOWUP_IN_FLIGHT
    ]
    for uuid, _ in leftovers:
        _FOLLOWUP_ANCHORS.pop(uuid, None)
    return [(entry[1], entry[2]) for _, entry in leftovers]


_TURN_HEADERS: dict[str, str] = {
    "task_finished": "\N{BELL} Background task finished",
    "scheduled_wakeup": "\N{ALARM CLOCK} Scheduled wake-up",
    "monitor_event": "\N{SATELLITE ANTENNA} Monitor",
    # #812: an asyncRewake hook's findings (e.g. security-guidance's commit
    # review). Always pushed, never folded (D-4 — see FOLDABLE_REASONS).
    "hook_rewake": "\N{HOOK} Hook feedback",
}
# Reasons whose final is pushed (the user is waiting for it); Monitor ticks
# can be many per minute, so they arrive silently (#776 D-6).
_TURN_PUSH_REASONS = frozenset(
    {"task_finished", "scheduled_wakeup", "hook_rewake", "unknown"}
)
# A wake turn gets a progress message only if it outlives this, uses a tool
# or raises an approval (#776 D-10) — short turns send just their final.
_TURN_LAZY_PROGRESS_S = 5.0
# How long a closing turn waits for a progress send already in flight. Well
# under the run-end close's own 60 s, so the final still gets its share.
_TURN_PROGRESS_CLOSE_WAIT_S = 30.0
# #806: run-close reasons meaning the user cancelled an in-flight turn. /new
# sets the same ``cancel_requested`` event as /cancel, so both arrive here
# as "cancel" (``_bg_close_reason``); closes the lifecycle initiates itself
# (abs_cap, error, idle_no_tasks, …) keep the error final.
_TURN_CANCEL_REASONS = frozenset({"cancel"})


def _live_closing_hooks_notice(hooks: list[str], count: int | None = None) -> str:
    """#812: an automatic close cut a background hook short — its feedback
    (e.g. an asyncRewake security review) never reached the session.

    ``count`` is how many were still running (the live hook processes);
    ``hooks`` the distinct events they could be. Hook frames carry no pid,
    so one running hook among Stop and UserPromptSubmit candidates reads
    "a background hook (Stop or UserPromptSubmit)" — never "2 hooks".
    Without ``count`` each entry is one hook (script labels)."""
    n = len(hooks) if count is None else count
    shown = [h[:40] for h in hooks[:3]]
    more = f" (+{len(hooks) - 3} more)" if len(hooks) > 3 else ""
    if n == 1:
        names = (
            shown[0] if len(shown) == 1 else f"{', '.join(shown[:-1])} or {shown[-1]}"
        ) + more
        return (
            f"\N{HOURGLASS WITH FLOWING SAND} Closing session — a background hook "
            f"({names}) was still running; its feedback wasn't delivered."
        )
    names = ", ".join(shown) + more
    return (
        f"\N{HOURGLASS WITH FLOWING SAND} Closing session — {n} background hooks "
        f"({names}) were still running; their feedback wasn't delivered."
    )


def _format_hold_span(seconds: float) -> str:
    """#829: "30 min" / "1 min" / "45 s" for the closing notice."""
    if seconds < 60:
        return f"{max(1, round(seconds))} s"
    return f"{round(seconds / 60)} min"


def _format_limit_span(seconds: float) -> str:
    """#887: "4 h" / "1.5 h" / "10 min" for the session time limit."""
    if seconds >= 3600:
        return f"{round(seconds / 3600, 1):g} h"
    return _format_hold_span(seconds)


# #887: the run (or a live turn) failed because Untether closed the session at
# ``live_session_max_s`` with the turn still running. Whether the next message
# continues the session is only known once the process has exited — the
# ``"closed"`` follow-up (``_live_closed_notice``) says so.
_ABS_CAP_HINT = (
    "Untether closed this session at its time limit (`live_session_max_s`)"
    " before this turn finished. Claude Code did not archive or expire it"
    " \N{EM DASH} the next note says whether your reply continues the same"
    " session."
)


def _run_error_hint(
    raw_error: str, *, usage: dict[str, Any] | None, close_reason: str | None
) -> str | None:
    """The hint shown with a failed run's error (#887).

    ``get_error_hint`` only sees the error text; two things it cannot know:
    - Untether itself closed the session at its time limit (``abs_cap``) —
      say that, whatever the CLI's dying words were;
    - ``error_during_execution`` means "the session could not be loaded"
      (#228) only for a run that never had a turn. With a reported
      ``num_turns`` above zero the session loaded and ran, so telling the
      user to send /new would throw away a resumable conversation."""
    if close_reason == "abs_cap":
        return _ABS_CAP_HINT
    # #962: Codex app-server's typed error outranks the text patterns.
    # #1196: Claude's turn / budget limit, whatever the result text says.
    subtype = (usage or {}).get("subtype")
    limit_hint = (
        _get_error_hint(subtype)
        if subtype in ("error_max_turns", "error_max_budget_usd")
        else None
    )
    hint = (
        _codex_error_info_hint(
            (usage or {}).get("codex_error_info"),
            (usage or {}).get("codex_resets_at"),
        )
        or limit_hint
        or _get_error_hint(raw_error)
    )
    if hint == _SESSION_NOT_LOADED_HINT:
        turns = (usage or {}).get("num_turns")
        if isinstance(turns, int) and not isinstance(turns, bool) and turns > 0:
            return None
    return hint


# #1072: how long an ``abs_cap`` closing notice (between turns) waits for the
# finishing turn's final to be handed to the transport.
_CLOSING_NOTICE_FINAL_WAIT_S = 10.0
_CLOSING_NOTICE_POLL_S = 0.05


_CODEX_JOBS_CLOSED_LINE = (
    "Codex plugin jobs stop when the session closes, and their results can't "
    "be fetched afterwards."
)


def _live_closing_notice(
    reason: str,
    tasks: list[str],
    hooks: list[str] | None = None,
    hook_count: int | None = None,
    *,
    max_hold_s: float | None = None,
    rearm_on_progress: bool = True,
    mid_turn: bool = False,
    max_s: float | None = None,
    codex_jobs: list[str] | None = None,
) -> str:
    """User-facing text for a live session closing over running background
    tasks (#776) or background hooks (#812, automatic closes only).

    #1186 step 3: ``codex_jobs`` (Codex plugin jobs the close stops) are
    named with the tasks, plus a line saying their results are gone.

    #829: it never promises "reply to continue" — whether the next message
    continues the same session is only known once the process has exited
    (the ``"closed"`` follow-up, ``_live_closed_notice``).

    #887: ``mid_turn`` — an ``abs_cap`` close cut a running turn short (it
    outlived the grace after ``max_s``, the session time limit). That is
    announced even with no task to name."""
    if codex_jobs:
        text = _live_closing_notice(
            reason,
            [*tasks, *codex_jobs],
            hooks,
            hook_count,
            max_hold_s=max_hold_s,
            rearm_on_progress=rearm_on_progress,
            mid_turn=mid_turn,
            max_s=max_s,
        )
        return f"{text}\n{_CODEX_JOBS_CLOSED_LINE}"
    if hooks:
        hook_text = _live_closing_hooks_notice(hooks, hook_count)
        if not tasks and not (reason == "abs_cap" and mid_turn):
            return hook_text
        return f"{hook_text}\n{_live_closing_notice(reason, tasks, max_hold_s=max_hold_s, rearm_on_progress=rearm_on_progress, mid_turn=mid_turn, max_s=max_s)}"
    if reason == "abs_cap" and mid_turn and not tasks:
        span = f" ({_format_limit_span(max_s)})" if max_s else ""
        return (
            f"\N{HOURGLASS WITH FLOWING SAND} Closing session — it reached the "
            f"session time limit{span} and the turn in progress didn't finish "
            "in time. Stopping it."
        )
    n = len(tasks)
    names = ", ".join(t[:60] for t in tasks[:3])
    if n > 3:
        names += f" (+{n - 3} more)"
    noun = f"{n} background task{'s' if n != 1 else ''}"
    if reason == "cancel":
        return f"\N{BLACK SQUARE FOR STOP} Stopping {noun}: {names}."
    if reason == "options_changed":
        return (
            f"\N{GEAR}\N{VARIATION SELECTOR-16} Settings changed — stopping {noun}: "
            f"{names}. Your message starts with the new settings."
        )
    if reason == "drain":
        return (
            f"\N{HOURGLASS WITH FLOWING SAND} Untether is restarting — stopping "
            f"{noun}: {names}."
        )
    it = "it" if n == 1 else "them"
    if reason == "max_hold" and rearm_on_progress and max_hold_s:
        why = f"with no progress for {_format_hold_span(max_hold_s)}"
    else:
        limit = {
            "max_hold": "the background hold limit",
            "abs_cap": "the session time limit",
            "budget_stop": "the cost budget",  # #896
            "max_elapsed": "the trigger's time limit",  # #1125
        }.get(reason, "the session limit")
        why = f"at {limit}"
    return (
        f"\N{HOURGLASS WITH FLOWING SAND} Closing session — {noun} still running "
        f"{why}: {names}. Stopping {it}."
    )


def _wake_cap_notice(cap: Any) -> str:
    """#925 §14.4: a self-paced wake-up chain hit ``[loop] max_iterations``
    and the session closed, dropping the pending wake-up."""
    count = (
        f" ({cap} wake-ups)"
        if isinstance(cap, int) and not isinstance(cap, bool) and cap > 0
        else ""
    )
    return (
        f"\N{ALARM CLOCK} Self-paced wake-up limit reached{count} — the "
        "pending wake-up was cancelled. Reply to continue."
    )


def _live_closed_notice(quarantined: bool, reason: str | None = None) -> str:
    """#829: the silent follow-up once a close that stopped tasks has ended —
    whether the next message continues the same session. Never after /new."""
    if reason == "new":
        return "\N{BLACK SQUARE FOR STOP} Stopped."
    if quarantined:
        return (
            "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} The session didn't stop "
            "cleanly, so your next message starts a fresh session (Claude won't "
            "remember this run). Partial work may be left in the working tree."
        )
    done = "\N{BLACK SQUARE FOR STOP} Stopped. " if reason == "cancel" else ""
    return (
        f"{done}\N{LEFTWARDS ARROW WITH HOOK}\N{VARIATION SELECTOR-16} Reply to "
        "continue in the same session."
    )


def _live_died_notice(
    *,
    rc: int | None,
    signal_name: str | None,
    tasks: list[str],
    quarantined: bool,
    name: str = "Claude",
) -> str:
    """#1001: an idle live session's process died without a close by
    Untether (killed from outside, OOM, a crash between turns). Says how it
    ended and which background tasks it took down, then whether the next
    message continues the same session (the #829 wording)."""
    if signal_name:
        how = f"terminated by {signal_name}"
        if rc is not None and rc > 0:
            how += f" / exit {rc}"
    elif rc:
        how = f"exit code {rc}"
    else:
        how = "the process exited"
    head = f"\N{WARNING SIGN}\N{VARIATION SELECTOR-16} The {name} session ended unexpectedly ({how})"
    n = len(tasks)
    if n:
        names = ", ".join(t[:60] for t in tasks[:3])
        if n > 3:
            names += f" (+{n - 3} more)"
        noun = f"{n} background task{'s' if n != 1 else ''}"
        head += f" — {noun} {'was' if n == 1 else 'were'} stopped: {names}."
    else:
        head += "."
    return f"{head}\n{_live_closed_notice(quarantined)}"


# #383 C4: the turn runs unplanned because the approved plan's background
# agents are still working (``TurnEvent.detail["plan_deferred"]``).
_PLAN_DEFERRED_LINE = (
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} Not re-planned: the approved plan's"
    " background agents are still running. Plan mode resumes when they finish."
)


def _turn_header(evt: TurnEvent) -> str | None:
    header = _turn_title(evt)
    if (evt.detail or {}).get("plan_deferred"):
        return f"{header}\n{_PLAN_DEFERRED_LINE}" if header else _PLAN_DEFERRED_LINE
    return header


def _turn_title(evt: TurnEvent) -> str | None:
    if evt.reason == "followup":
        return None
    base = _TURN_HEADERS.get(
        evt.reason, f"\N{BELL} {evt.engine.capitalize()} continued"
    )
    tasks = [t for t in (evt.detail or {}).get("tasks", []) if isinstance(t, str)]
    if evt.reason == "hook_rewake":
        hook_event = (evt.detail or {}).get("hook_event")
        if isinstance(hook_event, str) and hook_event:
            return f"{base} — {hook_event[:60]}"
        return base
    if evt.reason == "monitor_event" and len(tasks) == 1:
        return f"{base} — {tasks[0][:80]}"
    if evt.reason == "task_finished" and tasks:
        if len(tasks) == 1:
            name, continued = _split_continued(tasks[0])
            return f"{base} — {name[:80]}{continued}"
        # #825: name them (first three, 40 chars each) — a bare count left
        # the user guessing which finished.
        names = " · ".join(_short_label(t) for t in tasks[:_TURN_TITLE_MAX_NAMES])
        more = len(tasks) - _TURN_TITLE_MAX_NAMES
        suffix = f" (+{more} more)" if more > 0 else ""
        return f"\N{BELL} {len(tasks)} background tasks finished — {names}{suffix}"
    return base


_TURN_TITLE_MAX_NAMES = 3
_TURN_TITLE_NAME_CHARS = 40


def _split_continued(label: str) -> tuple[str, str]:
    """#892: a continued task's label and its ``(continued)`` mark, apart —
    the name is cut to fit, the mark always survives."""
    if label.endswith(CONTINUED_SUFFIX) and len(label) > len(CONTINUED_SUFFIX):
        return label[: -len(CONTINUED_SUFFIX)], CONTINUED_SUFFIX
    return label, ""


def _short_label(label: str) -> str:
    label, continued = _split_continued(" ".join(label.split()))
    if len(label) <= _TURN_TITLE_NAME_CHARS:
        return label + continued
    return (
        label[: _TURN_TITLE_NAME_CHARS - 1].rstrip()
        + "\N{HORIZONTAL ELLIPSIS}"
        + continued
    )


@dataclass(slots=True)
class _TurnCtx:
    """Per-turn delivery state for one follow-up turn of a live session."""

    turn: int
    reason: str
    tracker: ProgressTracker
    reply_to: MessageRef
    started_at: float
    notify: bool
    header: str | None
    command_uuid: str | None = None
    # The TurnEvent detail (task labels / ids / origin turn, #785/#795);
    # replaced by the completion's detail when the runner retro-attributes.
    detail: dict[str, Any] = field(default_factory=dict)
    edits: ProgressEdits | None = None
    progress_ref: MessageRef | None = None
    # #1029: the turn's progress sends ended with their delivery unknown —
    # stop asking for one, or every later action posts another copy.
    progress_gave_up: bool = False
    edits_scope: anyio.CancelScope | None = None
    lazy_scope: anyio.CancelScope | None = None
    create_scope: anyio.CancelScope | None = None
    delivery: dict[str, bool] = field(default_factory=lambda: {"sent": False})
    # #806: what ``_account_completion`` settled for this turn. A turn's
    # spend is accounted once: an aborted turn accounts before its
    # ``cancelled`` render, and if that render is interrupted ``aclose``'s
    # synthetic final must not account it again (/stats, runner.completed).
    accounting: _CompletionAccounting | None = None
    # Serialises progress creation: the lazy timer and the first action can
    # both ask for it (review finding, #776).
    progress_lock: anyio.Lock = field(default_factory=anyio.Lock)


class FollowupTurnRouter:
    """Routes a live run's TurnEvent segments to per-turn Telegram messages.

    Owned by ``handle_message``; ``run_runner_with_cancel`` hands it every
    ``TurnEvent`` plus the events that arrive while a follow-up turn is open.
    Everything Telegram-specific is injected, so the router is testable with
    plain callables.
    """

    def __init__(
        self,
        *,
        new_tracker: Callable[[], ProgressTracker],
        create_progress: Callable[[_TurnCtx], Awaitable[None]],
        close_progress: Callable[[_TurnCtx], Awaitable[None]],
        deliver: Callable[[CompletedEvent, _TurnCtx], Awaitable[None]],
        default_reply_to: MessageRef,
        followup_notify: bool,
        clock: Callable[[], float] = time.monotonic,
        anchor_for: Callable[[str | None], tuple[MessageRef, MessageRef | None] | None]
        | None = pop_followup_anchor,
        progress_for: Callable[[ActionEvent], bool] | None = None,
        deliver_cancelled: Callable[[_TurnCtx], Awaitable[None]] | None = None,
        on_turn_started: Callable[[], None] | None = None,
        discard_progress: Callable[[_TurnCtx], Awaitable[None]] | None = None,
        on_turn_opened: Callable[[_TurnCtx], None] | None = None,
        on_turn_ended: Callable[[_TurnCtx], None] | None = None,
    ) -> None:
        self._new_tracker = new_tracker
        # Re-reads ``[progress]`` so a hot-reloaded toggle reaches turns of
        # a live session, not only the next spawned run (rc15 integration
        # finding: ``show_context_usage = false`` was ignored by follow-ups).
        self._on_turn_started = on_turn_started
        # Sees the turn as soon as it is open, before any Telegram wait.
        self._on_turn_opened = on_turn_opened
        # Likewise as soon as its result is in: the next turn may be running
        # before this one's answer has been sent.
        self._on_turn_ended = on_turn_ended
        self._create_progress = create_progress
        self._close_progress = close_progress
        self._deliver = deliver
        self._default_reply_to = default_reply_to
        self._followup_notify = followup_notify
        self._clock = clock
        self._anchor_for = anchor_for
        # #785 part 2: which actions force a turn's progress message into
        # existence (None = every action, the rc11 behaviour).
        self._progress_for = progress_for
        # #806: renders a turn the user cancelled (None = the error final).
        self._deliver_cancelled = deliver_cancelled
        # #1015: removes a turn's progress message that no final will
        # replace (a ``no_query`` drop). None = leave it (tests, old wiring).
        self._discard_progress = discard_progress
        self._tg: Any = None
        self.current: _TurnCtx | None = None
        self.turns_delivered = 0
        # The message the live session's latest turn answered — where
        # session-level notices (closing, restart) belong.
        self.last_reply_to: MessageRef = default_reply_to
        # #795: turn number -> the message that turn answered (turn 1 is the
        # run's prompt). A wake turn replies to the turn that launched the
        # task it reports on.
        self._turn_anchors: dict[int, MessageRef] = {1: default_reply_to}

    def bind_task_group(self, tg: Any) -> None:
        self._tg = tg

    @property
    def active(self) -> bool:
        return self.current is not None

    def anchor_for_turn(self, turn: int | None) -> MessageRef:
        """#795: the message turn ``turn`` answered (default: the run's)."""
        if turn is None:
            return self._default_reply_to
        return self._turn_anchors.get(turn, self._default_reply_to)

    def _origin_anchor(self, detail: dict[str, Any] | None) -> MessageRef | None:
        origin = (detail or {}).get("origin_turn")
        if isinstance(origin, int) and not isinstance(origin, bool):
            return self._turn_anchors.get(origin)
        return None

    def _open(self, evt: TurnEvent) -> _TurnCtx:
        anchor: MessageRef | None = None
        placeholder: MessageRef | None = None
        if self._anchor_for is not None and evt.command_uuid:
            found = self._anchor_for(evt.command_uuid)
            if found is not None:
                anchor, placeholder = found
        if anchor is None and evt.reason != "followup":
            # #795: a wake turn about a background task replies to the
            # message whose turn launched that task.
            anchor = self._origin_anchor(evt.detail)
        notify = (
            self._followup_notify
            if evt.reason == "followup"
            else evt.reason in _TURN_PUSH_REASONS
            # #785: the second wake turn for one background-task finish
            # (the first already reported it) arrives without a push.
            and not (evt.detail or {}).get("already_announced")
        )
        ctx = _TurnCtx(
            turn=evt.turn,
            reason=evt.reason,
            tracker=self._new_tracker(),
            reply_to=anchor or self._default_reply_to,
            # #815: time the turn from when the CLI started it, not from its
            # first frame — a tool-free turn's first frame is its answer.
            started_at=self._clock() - max(0.0, evt.started_ago_s or 0.0),
            notify=notify,
            header=_turn_header(evt),
            command_uuid=evt.command_uuid,
            detail=dict(evt.detail or {}),
            # A follow-up's "⏳ queued" placeholder becomes its progress
            # message (edited in place) and is replaced by its final.
            progress_ref=placeholder,
        )
        self.current = ctx
        self.last_reply_to = ctx.reply_to
        self._turn_anchors[ctx.turn] = ctx.reply_to
        if self._on_turn_opened is not None:
            self._on_turn_opened(ctx)
        if self._tg is not None:
            self._tg.start_soon(self._lazy_progress, ctx)
        return ctx

    async def _lazy_progress(self, ctx: _TurnCtx) -> None:
        if self.current is not ctx:
            return
        scope = anyio.CancelScope()
        ctx.lazy_scope = scope
        # Only the wait is cancellable: cancelling a create mid-send would
        # orphan the message it just sent.
        with scope:
            await anyio.sleep(_TURN_LAZY_PROGRESS_S)
        if scope.cancelled_caught:
            return
        if self.current is ctx:
            await self._ensure_progress(ctx)

    async def _ensure_progress(self, ctx: _TurnCtx) -> None:
        async with ctx.progress_lock:
            # #1015: a request that queued on the lock behind the turn's
            # close (a ``no_query`` drop) must not open a progress message
            # for a turn that has already finished.
            if self.current is not ctx:
                return
            if ctx.edits is not None or ctx.delivery["sent"]:
                return
            if ctx.progress_gave_up:
                return
            try:
                # No limit while the turn is open (an approval request needs
                # this message, however late); ``aclose`` sets one.
                with anyio.CancelScope() as scope:
                    ctx.create_scope = scope
                    await self._create_progress(ctx)
                if scope.cancelled_caught:
                    logger.warning("live_turn.progress_timeout", turn=ctx.turn)
            except Exception:  # noqa: BLE001 — a progress message is best-effort
                logger.warning(
                    "live_turn.progress_failed", turn=ctx.turn, exc_info=True
                )

    async def _request_progress(self, ctx: _TurnCtx) -> None:
        """Create the progress message and wait for it, but in the run-level
        task group: a /cancel then ends only this wait, so it stops the
        engine at once, and ``aclose`` adopts the send still in flight."""
        if self._tg is None:
            await self._ensure_progress(ctx)
            return
        done = anyio.Event()

        async def create() -> None:
            try:
                await self._ensure_progress(ctx)
            finally:
                done.set()

        self._tg.start_soon(create)
        await done.wait()

    async def on_turn(self, evt: TurnEvent) -> None:
        if evt.phase == "started":
            if self.current is not None:
                await self._finish(self.current)
            if self._on_turn_started is not None:
                try:
                    self._on_turn_started()
                except Exception:  # noqa: BLE001
                    logger.debug("live_turn.on_started_failed", exc_info=True)
            ctx = self._open(evt)
            logger.info(
                "live_turn.started",
                turn=ctx.turn,
                reason=ctx.reason,
                command_uuid=ctx.command_uuid,
                push=ctx.notify,
            )
            return
        ctx = self.current
        if evt.reason == "no_query":
            # #928: the CLI's no-query result closed the turn ``init`` opened
            # for it — no final, /stats, cost delta, fold, panel edit or push.
            matched = ctx is not None and ctx.turn == evt.turn
            had_progress = matched and ctx is not None and ctx.edits is not None
            if matched and ctx is not None:
                if ctx.lazy_scope is not None:
                    ctx.lazy_scope.cancel()
                async with ctx.progress_lock:
                    # #1015: no final replaces a progress message the turn
                    # already showed — delete it, or it stays ``working ·
                    # 0s`` with a live cancel button for the whole session.
                    if self._discard_progress is not None:
                        try:
                            await self._discard_progress(ctx)
                        except Exception:  # noqa: BLE001
                            logger.debug(
                                "live_turn.discard_failed",
                                turn=ctx.turn,
                                exc_info=True,
                            )
                    await self._finish(ctx)
            logger.debug(
                "live_turn.no_query_dropped",
                turn=evt.turn,
                matched=matched,
                had_progress=had_progress,
            )
            return
        if ctx is None or ctx.turn != evt.turn:
            ctx = self._open(evt)
        elif ctx.reason == "unknown" and evt.reason not in ("unknown", "followup"):
            # #785: the runner attributed the turn at its completion (the
            # task it answered ended during it) — deliver the real header.
            ctx.reason = evt.reason
            ctx.header = _turn_header(evt)
            ctx.detail = dict(evt.detail or {})
            # #795: now that the task is known, reply to the message that
            # launched it (the final hasn't been sent yet).
            if (origin := self._origin_anchor(ctx.detail)) is not None:
                ctx.reply_to = origin
                self.last_reply_to = origin
                self._turn_anchors[ctx.turn] = origin
            logger.info(
                "live_turn.retro_attributed",
                turn=ctx.turn,
                reason=ctx.reason,
                header=ctx.header,
            )
        elif (
            ctx.reason == "task_finished"
            and evt.reason == "task_finished"
            and (evt.detail or {}).get("late_tasks")
        ):
            # #825: another task finished during this wake turn — name every
            # task in the header. Keep ``reply_to`` (the opening task's
            # anchor); a turn that opened as an already-announced repeat now
            # carries news, so it pushes.
            ctx.header = _turn_header(evt)
            ctx.detail = dict(evt.detail or {})
            ctx.notify = True
            logger.info(
                "live_turn.late_tasks_attributed",
                turn=ctx.turn,
                header=ctx.header,
            )
        elif (
            ctx.reason == "task_finished"
            and evt.reason == "task_finished"
            and "task_generations" not in ctx.detail
            and isinstance(raw_gens := (evt.detail or {}).get("task_generations"), dict)
        ):
            ctx.detail["task_generations"] = dict(raw_gens)
        ctx.delivery["ended"] = True  # #1815: /export has this turn's ending
        if self._on_turn_ended is not None:
            self._on_turn_ended(ctx)
        completed = CompletedEvent(
            engine=evt.engine,
            ok=bool(evt.ok),
            answer=evt.answer or "",
            resume=evt.resume,
            error=evt.error,
            usage=evt.usage,
        )
        if ctx.lazy_scope is not None:
            ctx.lazy_scope.cancel()
        # Wait out a progress send already in flight so the final replaces it
        # rather than leaving it orphaned.
        async with ctx.progress_lock:
            try:
                await self._deliver(completed, ctx)
                self.turns_delivered += 1
            except Exception:  # noqa: BLE001
                logger.warning(
                    "live_turn.delivery_failed", turn=ctx.turn, exc_info=True
                )
            await self._finish(ctx)

    async def on_event(self, evt: UntetherEvent) -> None:
        ctx = self.current
        if ctx is None:
            return
        if (
            isinstance(evt, ActionEvent)
            and ctx.edits is None
            # #819: a status-line value never forces the turn's progress
            # message (keeps the lazy progress and #785 folding intact).
            and evt.action.kind != "telemetry"
            and (self._progress_for is None or self._progress_for(evt))
        ):
            try:
                await self._request_progress(ctx)
            except anyio.get_cancelled_exc_class():
                ctx.tracker.note_event(evt)  # the cancelled card lists it
                raise
        if ctx.edits is not None:
            await ctx.edits.on_event(evt)
        else:
            ctx.tracker.note_event(evt)

    async def _finish(self, ctx: _TurnCtx) -> None:
        if ctx.lazy_scope is not None:
            ctx.lazy_scope.cancel()
        if self.current is ctx:
            self.current = None
        try:
            await self._close_progress(ctx)
        except Exception:  # noqa: BLE001
            logger.debug("live_turn.close_failed", turn=ctx.turn, exc_info=True)

    async def aclose(self, reason: str | None = None) -> None:
        """Run end: a turn still open lost its process (closed / killed
        mid-turn) — tell the user rather than leave it silent or orphaned.

        ``reason`` is why the run ended (the bridge's close reason). A turn
        the user cancelled (/cancel or /new) renders like a cancelled first
        turn (#806); anything else — crash, abs_cap, close grace — keeps the
        error final."""
        ctx = self.current
        if ctx is None:
            return
        if ctx.lazy_scope is not None:
            ctx.lazy_scope.cancel()
        ctx.progress_gave_up = True  # a queued request must not start another
        if ctx.create_scope is not None:
            ctx.create_scope.deadline = (
                anyio.current_time() + _TURN_PROGRESS_CLOSE_WAIT_S
            )
        async with ctx.progress_lock:
            if self.current is not ctx:
                return
            if (
                not ctx.delivery["sent"]
                and reason in _TURN_CANCEL_REASONS
                and self._deliver_cancelled is not None
            ):
                logger.info(
                    "live_turn.cancelled",
                    turn=ctx.turn,
                    reason=reason,
                    turn_reason=ctx.reason,
                )
                try:
                    await self._deliver_cancelled(ctx)
                except Exception:  # noqa: BLE001
                    logger.debug("live_turn.cancel_delivery_failed", exc_info=True)
            if not ctx.delivery["sent"]:
                logger.info(
                    "live_turn.interrupted",
                    turn=ctx.turn,
                    reason=ctx.reason,
                    close_reason=reason,
                )
                try:
                    await self._deliver(
                        CompletedEvent(
                            engine=ctx.tracker.engine,
                            ok=False,
                            answer="",
                            error="the session ended before this turn finished",
                        ),
                        ctx,
                    )
                except Exception:  # noqa: BLE001
                    logger.debug("live_turn.interrupt_delivery_failed", exc_info=True)
            await self._finish(ctx)


# #952: engines whose CompletedEvent.usage carries a turn count. For these a
# failed resume with ``num_turns == 0`` (or no result at all) means the
# session never got going (#45). Codex, OpenCode and Pi never report turns,
# so for them only an error that names the resume itself clears the session.
_TURN_COUNT_ENGINES = frozenset({"claude", "amp"})
_RESUME_FAILURE_RE = re.compile(
    r"no rollout found"  # codex: thread/resume failed
    r"|thread/resume failed"
    r"|session not found"  # opencode: NotFoundError
    r"|no session found"  # pi: No session found matching '…'
    r"|finished but no session_id"  # codex/opencode: never confirmed it
    r"|failed to load on resume"  # pi: zero events on a resumed run
    r"|antigravity conversation not found",  # agy: unknown --conversation (#558)
    re.IGNORECASE,
)
_SESSION_CLEARED_NOTICE = (
    "\N{INFORMATION SOURCE}\N{VARIATION SELECTOR-16} The saved session couldn't"
    " be resumed, so it was cleared \N{EM DASH} your next message starts a new"
    " session."
)
# #1070: the hint for a failed resume of a session that isn't the chat's
# saved one (a stale resume line — #1052 keeps the saved session). Replaces
# the generic "could not be loaded … Send /new" advice, which would throw a
# healthy saved session away.
_STALE_RESUME_HINT = (
    "The session that resume line names couldn't be loaded \N{EM DASH} it may"
    " have been archived or expired. This chat's saved session isn't affected:"
    " send your next message without the resume line to carry on."
)
# #1168: the #228 hint for a failed resume whose saved session was just
# cleared. The card also shows ``_SESSION_CLEARED_NOTICE``, so "Send /new"
# would be a second, unneeded step; the plain #228 hint stays for runs where
# nothing was cleared.
_SESSION_NOT_LOADED_CLEARED_HINT = (
    "The session could not be loaded \N{EM DASH} Claude Code may have"
    " archived or expired it. Just send your message again to start a fresh"
    " session."
)
_SESSION_NOT_FOUND_CLEARED_HINT = (
    "The saved session wasn't found \N{EM DASH} it may have been deleted or"
    " expired. Just send your message again to start a fresh session."
)
# #1047: pre-spawn refusals (``usage[PRESPAWN_BLOCKED_KEY]``) that are
# answered with their own text alone, in place of the progress card: no
# error header, code block or footers, and ``session.summary.no_events`` at
# INFO, since nothing was meant to start. Antigravity's ``/continue`` with no
# conversation of this project's own to resume (#1039) is an answer, not a
# failure; so is an Antigravity "Ask me" run refused because Telegram
# approvals aren't ready for the project (#980: the text says what to do),
# and so is Antigravity's /compact with no conversation to compact (#1114)
# or on an agy that offers no headless /compact (#1472).
# The other pre-spawn refusals (RAM, concurrency, OpenCode 2.x, Antigravity's
# other blocks) still render as an error card.
_PLAIN_PRESPAWN_BLOCKS = frozenset(
    {
        "continue_unresolved",
        "gate_missing",
        "gate_not_ready",
        "gate_foreign_config",
        "gate_self_protect",
        "compact_no_conversation",
        "compact_unavailable",  # #1472
        "codex_mode_needs_app_server",  # #1444
        "session_other_project",  # OpenCode
        "plan_withdrawn",  # #1881
    }
)


# #1082: pre-spawn refusals whose ``session.summary.no_events`` is INFO — the
# plain ones above, plus a refused invalid session or model id
# (``invalid_argument``), which still renders as an error card.
_INFO_PRESPAWN_BLOCKS = _PLAIN_PRESPAWN_BLOCKS | {engine_argv.INVALID_ARGUMENT_BLOCK}


_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _code_span_entities(text: str) -> tuple[str, list[dict[str, Any]]]:
    """#1080: a plain refusal's `command` spans become code entities (no
    literal backticks); every other character is sent verbatim."""
    parts: list[str] = []
    entities: list[dict[str, Any]] = []
    pos = offset = 0
    for match in _CODE_SPAN_RE.finditer(text):
        before = text[pos : match.start()]
        code = match.group(1)
        parts += [before, code]
        offset += _utf16_len(before)
        entities.append({"type": "code", "offset": offset, "length": _utf16_len(code)})
        offset += _utf16_len(code)
        pos = match.end()
    parts.append(text[pos:])
    return "".join(parts), entities


def _plain_prespawn_refusal(usage: dict[str, Any] | None) -> str | None:
    """The pre-spawn block reason when the refusal is a plain reply, else
    None (#1047)."""
    reason = prespawn_blocked_reason(usage)
    return reason if reason in _PLAIN_PRESPAWN_BLOCKS else None


# #1032: the only callback prefix a pre-spawn refusal may carry.
_PRESPAWN_BUTTON_PREFIXES = ("agy_trust:",)


def _prespawn_buttons(usage: dict[str, Any] | None) -> list[list[dict[str, str]]]:
    """A plain refusal's keyboard (``usage[PRESPAWN_BUTTONS_KEY]``): rows of
    ``{text, callback_data}`` with an allow-listed prefix within Telegram's
    64 bytes. Anything else is dropped (and logged), never half-rendered."""
    raw = (usage or {}).get(PRESPAWN_BUTTONS_KEY)
    if raw is None:
        return []
    ok = isinstance(raw, list) and all(
        isinstance(row, list)
        and row
        and all(
            isinstance(b, dict)
            and set(b) == {"text", "callback_data"}
            and isinstance(b["text"], str)
            and b["text"]
            and isinstance(b["callback_data"], str)
            and b["callback_data"].startswith(_PRESPAWN_BUTTON_PREFIXES)
            and len(b["callback_data"].encode("utf-8")) <= 64
            for b in row
        )
        for row in raw
    )
    if not ok:
        logger.warning("handle.prespawn_buttons_dropped", kind=type(raw).__name__)
        return []
    return raw


# #1388: a prompt the RAM guard would refuse is held, not dropped.
_RAM_HOLD_POLL_S = 15.0
_RAM_HOLD_MAX_S = 300.0
_RAM_HOLD_QUOTE_MAX = 1500
_RAM_HOLD_TEXT = (
    "⏳ Not enough free RAM to start this run yet, so it's on hold. It starts"
    " by itself when memory frees up (checked every 15 s, for up to 5 min)."
    " /cancel drops it."
)


async def _hold_for_ram(
    cfg: ExecBridgeConfig,
    runner: Runner,
    *,
    resume_token: ResumeToken | None,
    running_task: RunningTask | None,
    incoming: IncomingMessage,
    user_ref: MessageRef,
) -> None:
    """#1388: while the pre-spawn RAM guard would refuse this run, wait
    (bounded, /cancel-able) instead of refusing at once. The run stays the
    chat's running task, so queued follow-ups keep their order and /cancel
    works as usual. Returns when RAM frees, on /cancel or at the time limit;
    the runner's own guard then decides as before. Never raises."""
    check = getattr(runner, "_check_prespawn_ram_guard", None)
    if check is None:
        return
    notice_ref: MessageRef | None = None
    try:
        block = check(resume_token)
        if block is None or prespawn_blocked_reason(block.usage) != "ram":
            return
        started = anyio.current_time()
        logger.info("prespawn.ram_hold.started", engine=runner.engine)
        notice_ref = await cfg.transport.send(
            channel_id=incoming.channel_id,
            message=RenderedMessage(text=_RAM_HOLD_TEXT, extra={}),
            options=SendOptions(
                reply_to=user_ref, notify=True, thread_id=incoming.thread_id
            ),
        )
        cancel = running_task.cancel_requested if running_task else anyio.Event()
        outcome = "timeout"
        while anyio.current_time() - started < _RAM_HOLD_MAX_S:
            with anyio.move_on_after(_RAM_HOLD_POLL_S):
                await cancel.wait()
            if cancel.is_set():
                outcome = "cancelled"
                break
            block = check(resume_token)
            if block is None or prespawn_blocked_reason(block.usage) != "ram":
                outcome = "freed"
                break
        logger.info(
            "prespawn.ram_hold.ended",
            engine=runner.engine,
            outcome=outcome,
            waited_s=round(anyio.current_time() - started, 1),
        )
        if notice_ref is None:
            return
        if outcome != "timeout":
            await cfg.transport.delete(ref=notice_ref)
            return
        # Never lose the prompt (a voice transcript exists nowhere else).
        quote = incoming.text.strip()
        if len(quote) > _RAM_HOLD_QUOTE_MAX:
            quote = quote[:_RAM_HOLD_QUOTE_MAX] + "…"
        await cfg.transport.edit(
            ref=notice_ref,
            message=RenderedMessage(
                text=(
                    "⌛ Still not enough free RAM after 5 min, so this run wasn't"
                    " started. Your message, to send again:\n\n" + quote
                ),
                extra={},
            ),
        )
    except Exception:  # noqa: BLE001 — the hold must never break the run
        logger.warning("prespawn.ram_hold.failed", exc_info=True)


def _resume_failure_clears_session(
    engine: str, usage: Mapping[str, Any] | None, error: object
) -> bool:
    """Whether a failed resumed run should clear the saved session (#45, #952)."""
    if usage and "num_turns" in usage:
        return not usage.get("num_turns")
    if engine in _TURN_COUNT_ENGINES:
        return True
    return bool(error) and _RESUME_FAILURE_RE.search(str(error)) is not None


async def handle_message(
    cfg: ExecBridgeConfig,
    *,
    runner: Runner,
    incoming: IncomingMessage,
    resume_token: ResumeToken | None,
    context: RunContext | None = None,
    context_line: str | None = None,
    strip_resume_line: Callable[[str], bool] | None = None,
    running_tasks: RunningTasks | None = None,
    on_thread_known: Callable[[ResumeToken, anyio.Event], Awaitable[None]]
    | None = None,
    on_resume_failed: Callable[[ResumeToken], Awaitable[bool | None]] | None = None,
    progress_ref: MessageRef | None = None,
    clock: Callable[[], float] = time.monotonic,
    quarantine_store: QuarantineStore | None = None,
    outbox_since: float | None = None,
    may_start: Callable[[], Awaitable[bool]] | None = None,
    on_spawn: Callable[[bool], None] | None = None,
    _auto_continued_count: int = 0,
    _empty_resent_count: int = 0,
    _stream_idle_retried_count: int = 0,
    _outbox_sent: set[tuple[str, int, int]] | None = None,
) -> None:
    """``on_spawn`` (#1568) is called with True as the engine is launched, and
    with False if a pre-spawn guard then refused or /cancel came first, so a
    caller whose last call wasn't True knows nothing ran. The recovery
    re-entries don't pass it on: by then a run has happened."""
    # #924: wall-clock start of this executor dispatch (same clock as the
    # filesystem). Only outbox entries that changed since then are sent; the
    # recovery re-entries below inherit it. Taken here when the caller (tests,
    # API users) didn't supply one.
    run_outbox_since = outbox_since if outbox_since is not None else time.time()
    # #1801: a recovery re-entry reads the same folder, so it starts with what
    # was sent before it. Files over the limit aren't carried: it may send them.
    # The same set, as a send still on its way may yet turn out to have failed.
    outbox_seen: set[tuple[str, int, int]] = set()
    outbox_sent = _outbox_sent if _outbox_sent is not None else set()
    from .telegram.outbox_delivery import run_outbox_subdir

    # #1594: this dispatch's own outbox folder, so concurrent runs on one
    # project (another chat, topic or a trigger) never send each other's files.
    outbox_subdir = run_outbox_subdir(
        incoming.channel_id, incoming.thread_id, run_outbox_since
    )

    def _run_outbox_dir(oc: Any) -> str:
        return _join_outbox(oc.outbox_dir, outbox_subdir)

    failed_told: set[tuple[str, str, bool]] = set()

    def _untold(result: Any) -> Any:
        """A file Telegram keeps refusing is retried by every later delivery of
        this run; the chat hears of it once."""
        result.failed = [f for f in result.failed if f not in failed_told]
        failed_told.update(result.failed)
        return result

    outside_seen: set[tuple[str, int, int]] = set()

    def _outside_and_prune(oc: Any, run_root: Path) -> tuple[int, str] | None:
        """#1594 (c, d): count fresh files written beside this run's folder
        (never sent: they may be another chat's) and, with clean-up on,
        remove week-old run folders. ``None`` when the run had no folder."""
        if not outbox_subdir:
            return None
        from .telegram.outbox_delivery import (
            _OUTBOX_FRESH_GRACE_S,
            count_outside_run_folder,
            prune_old_run_folders,
        )

        count = count_outside_run_folder(
            run_root,
            oc.outbox_dir,
            since=run_outbox_since - _OUTBOX_FRESH_GRACE_S,
            seen=outside_seen,
        )
        if count:
            logger.warning(
                "outbox.outside_run_folder",
                count=count,
                run_folder=_run_outbox_dir(oc),
            )
        if getattr(oc, "outbox_cleanup", True):
            prune_old_run_folders(run_root, oc.outbox_dir, keep=outbox_subdir)
        return count, _run_outbox_dir(oc)

    def _remove_empty_run_folder() -> None:
        """#1806: deliveries during the run keep its folder, for a background
        command that writes there later. It goes once the run is over."""
        from .telegram.outbox_delivery import cleanup_outbox
        from .utils.paths import get_run_base_dir

        oc = _load_outbox_settings(cfg)
        run_root = get_run_base_dir()
        if oc is not None and run_root is not None and oc.outbox_cleanup:
            cleanup_outbox(run_root, _run_outbox_dir(oc))

    logger.info(
        "handle.incoming",
        channel_id=incoming.channel_id,
        user_msg_id=incoming.message_id,
        resume=resume_token.value if resume_token else None,
        text_len=len(incoming.text),
    )
    # #205 / #1782: a message may carry credentials or personal details.
    logger.debug(
        "handle.incoming_text",
        user_msg_id=incoming.message_id,
        text=incoming.text,
    )

    # #631 (T6): resolve the quarantine store ONCE for this call — either
    # the caller-injected store (tests / explicit wiring) or the
    # process-wide singleton. All three quarantine call sites below (the
    # W2 divert check here, the W2 healthy-clear in _deliver_final, and
    # the W1 quarantine in the auto-resend block) use this resolved
    # reference. Recursive re-entries (auto-resend, auto-continue) pass it
    # through explicitly via the ``quarantine_store=`` kwarg so an
    # injected store survives recursion instead of falling back to the
    # singleton partway through a recovery chain.
    try:
        _qstore: QuarantineStore | None = quarantine_store or get_quarantine_store()
    except Exception:  # noqa: BLE001 — a store failure must never block
        # message handling; the sites below already tolerate a None store.
        logger.debug("session.quarantine_store_resolve_failed", exc_info=True)
        _qstore = None

    # #632 (W2): a session marked quarantined (forced teardown after a
    # result — see claude.py's post-result subcountdown) may have a
    # dangling upstream turn and is unsafe to resume. Divert to a fresh
    # session proactively rather than waiting for another empty-result
    # anomaly. Runs on every entry, including recursive auto-resend/
    # auto-continue re-entries — a cheap in-memory dict lookup.
    if resume_token is not None:
        try:
            _quarantined = (
                _qstore.is_quarantined(runner.engine, resume_token.value)
                if _qstore is not None
                else False
            )
        except Exception:  # noqa: BLE001 — a store failure must never
            # block message handling.
            logger.debug("session.quarantine_check_failed", exc_info=True)
            _quarantined = False
        if _quarantined:
            logger.info(
                "session.resume_diverted_fresh",
                engine=runner.engine,
                session_id=resume_token.value,
                reason="quarantined",
            )
            # #647: announce the divert. Without this the fresh session
            # answers confidently with no context and no signal that
            # continuity was lost (observed live: "The last session wrapped
            # cleanly. Which thread should I 'continue'?").
            with contextlib.suppress(Exception):
                await cfg.transport.send(
                    channel_id=incoming.channel_id,
                    message=RenderedMessage(
                        text=(
                            "ℹ️ Starting a fresh session — the previous one "
                            "ended in a state that can't be resumed safely, "
                            "so its context isn't carried over."
                        )
                    ),
                    options=SendOptions(thread_id=incoming.thread_id),
                )
            if on_resume_failed is not None:
                try:
                    await on_resume_failed(resume_token)
                except Exception:  # noqa: BLE001
                    logger.debug("session.clear_failed", exc_info=True)
            resume_token = None

    # #633 (W4): one-owner-per-session serialisation. rc7 recovers *after* a
    # session is poisoned; this stops it happening. If a subprocess for this
    # session is still alive (typically lingering in post-result limbo holding
    # MCP children open), spawning `--resume` now would give one session id two
    # concurrent owners — the exact race that leaves the upstream turn dangling
    # on an unresolved tool_use and makes the next resume return 0 turns / $0.
    #
    # The wait is condition-based and bounded: it returns the moment the prior
    # owner deregisters, and on timeout we quarantine and go fresh rather than
    # racing. Only for an engine with a live-session backend (#977: Claude,
    # Codex app-server, Antigravity) — no other engine keeps a process that
    # holds the session, or a registry of owners to wait on.
    _live = live_backend(runner.engine)
    if resume_token is not None and _live is not None:
        _ac_cfg = _load_auto_continue_settings()
        if getattr(_ac_cfg, "serialize_session_owner", True):
            try:
                _handoff_s = getattr(_ac_cfg, "session_handoff_timeout_s", 30.0)
                if resume_token.is_continue:
                    # #1733: names no session, so it waits on its directory.
                    # ``inject_live_followup`` has already waited out the
                    # limit; this only covers a close that began since.
                    from .utils.paths import get_run_base_dir

                    _exited = await wait_closing_exited(
                        _live, get_run_base_dir(), min(_handoff_s, 15.0)
                    )
                    _handoff = "free" if _exited else "timed_out"
                else:
                    _handoff = await _live.wait_for_handoff(
                        resume_token.value, _handoff_s
                    )
                # #647: the base timeout expired while the prior owner is
                # still alive. If it is alive because it is legitimately
                # finishing background work (default-background subagents,
                # #646), don't silently abandon its context — tell the user
                # why the reply is delayed and keep waiting. Still
                # condition-based (resolves the instant the owner exits) and
                # bounded by ``session_handoff_bg_timeout_s``.
                if _handoff == "timed_out":
                    _bg_count = _live.live_bg_count(resume_token.value)
                    _bg_budget = float(
                        getattr(_ac_cfg, "session_handoff_bg_timeout_s", 600.0)
                    )
                    if _bg_count > 0 and _bg_budget > 0:
                        logger.info(
                            "session.handoff_bg_extended",
                            engine=runner.engine,
                            session_id=resume_token.value,
                            live_bg_count=_bg_count,
                            bg_timeout_s=_bg_budget,
                        )
                        _plural = "s" if _bg_count != 1 else ""
                        with contextlib.suppress(Exception):
                            await cfg.transport.send(
                                channel_id=incoming.channel_id,
                                message=RenderedMessage(
                                    text=(
                                        f"⏳ The previous session is still "
                                        f"finishing {_bg_count} background "
                                        f"task{_plural} — waiting up to "
                                        f"{int(_bg_budget // 60)} min so your "
                                        f"context carries over. Send /new to "
                                        f"drop it and start fresh instead."
                                    )
                                ),
                                options=SendOptions(thread_id=incoming.thread_id),
                            )
                        _handoff = await _live.wait_for_handoff(
                            resume_token.value, _bg_budget
                        )
            except Exception:  # noqa: BLE001 — never block message handling
                # Fail CLOSED. The entire point of this gate is to never resume
                # a session that might still be owned; treating a broken check
                # as "safe to resume" would silently reinstate the race it
                # exists to prevent. Logged at WARNING (not debug) so a
                # persistent failure surfaces as degraded continuity instead of
                # quietly making every resume fresh.
                # #668: bind session/engine/chat so a persistent probe failure
                # is attributable — without these the issue-watcher dedups every
                # chat's failure into one indistinguishable report. Matches the
                # sibling session.handoff / session.handoff_bg_extended events.
                logger.warning(
                    "session.handoff_check_failed",
                    engine=runner.engine,
                    session_id=resume_token.value,
                    chat_id=incoming.channel_id,
                    exc_info=True,
                )
                _handoff = "timed_out"
            if _handoff != "free":
                logger.info(
                    "session.handoff",
                    engine=runner.engine,
                    session_id=resume_token.value,
                    outcome=_handoff,
                )
            if _handoff == "exited":
                # #647: the owner may have exited because the post-result
                # ceiling SIGTERM'd it and quarantined the session while we
                # were waiting (the two paths interact — the incident that
                # reproduced this issue carried reason=quarantined, not
                # handoff_timeout). Re-check quarantine so the wait's outcome
                # can't resume a session marked unsafe moments earlier — and
                # announce the context loss instead of silently answering
                # from a fresh session.
                try:
                    _q_after = (
                        _qstore.is_quarantined(runner.engine, resume_token.value)
                        if _qstore is not None
                        else False
                    )
                except Exception:  # noqa: BLE001
                    logger.debug("session.quarantine_check_failed", exc_info=True)
                    _q_after = False
                if _q_after:
                    logger.warning(
                        "session.resume_diverted_fresh",
                        engine=runner.engine,
                        session_id=resume_token.value,
                        reason="quarantined_during_handoff",
                    )
                    with contextlib.suppress(Exception):
                        await cfg.transport.send(
                            channel_id=incoming.channel_id,
                            message=RenderedMessage(
                                text=(
                                    "⚠️ The previous session had to be "
                                    "terminated while its background tasks "
                                    "were still running — starting a fresh "
                                    "session. Its context couldn't be "
                                    "carried over."
                                )
                            ),
                            options=SendOptions(thread_id=incoming.thread_id),
                        )
                    if on_resume_failed is not None:
                        try:
                            await on_resume_failed(resume_token)
                        except Exception:  # noqa: BLE001
                            logger.debug("session.clear_failed", exc_info=True)
                    resume_token = None
            if _handoff == "timed_out":
                # The prior owner is still alive. Start fresh rather than
                # racing it.
                #
                # Deliberately NOT quarantined: a handoff timeout means the
                # session is *busy*, not that it is known-corrupt, and a
                # quarantine marker persists for 7 days and permanently
                # diverts the session — too destructive for "the previous run
                # was slow to tear down". Clearing the stored token is enough,
                # because nothing will reference the old id afterwards. If that
                # process does go on to be force-killed after a result, the
                # existing W2 path (`quarantine_on_forced_teardown`) quarantines
                # it at the point we actually have evidence of poisoning.
                logger.warning(
                    "session.resume_diverted_fresh",
                    engine=runner.engine,
                    session_id=resume_token.value,
                    reason="handoff_timeout",
                )
                # #647: never divert silently — a confidently contextless
                # answer with no signal that continuity was lost is the worst
                # outcome. One line, before the fresh run starts.
                with contextlib.suppress(Exception):
                    await cfg.transport.send(
                        channel_id=incoming.channel_id,
                        message=RenderedMessage(
                            text=(
                                "⚠️ The previous session was still busy after "
                                "the wait — starting a fresh session. Its "
                                "context couldn't be carried over."
                            )
                        ),
                        options=SendOptions(thread_id=incoming.thread_id),
                    )
                if on_resume_failed is not None:
                    try:
                        await on_resume_failed(resume_token)
                    except Exception:  # noqa: BLE001
                        logger.debug("session.clear_failed", exc_info=True)
                resume_token = None

    if resume_token is None and context is not None and context.approved_plan:
        # #1822: diverted above to a fresh session, which has no plan.
        from .utils.antigravity_plan import drop_approval

        drop_approval(context.approved_plan)

    # #1717: a /new sent while this waited (cwd lookup, hand-off, a recovery
    # re-entry's gap) found no running task to cancel. Asked right before the
    # run registers below, with no await in between once it says yes.
    if may_start is not None and not await may_start():
        logger.info(
            "handle.superseded_by_new",
            channel_id=incoming.channel_id,
            user_msg_id=incoming.message_id,
            engine=runner.engine,
            resume=resume_token.value if resume_token else None,
        )
        return

    started_at = clock()
    is_resume_line = runner.is_resume_line
    resume_strip = strip_resume_line or is_resume_line
    bare_text = _strip_resume_lines(incoming.text, is_resume_line=resume_strip)
    _preamble_oc = _load_outbox_settings(cfg)
    _outbox_base = _preamble_oc.outbox_dir if _preamble_oc else DEFAULT_OUTBOX_DIR
    _run_subdir = outbox_subdir
    _run_folder = _join_outbox(_outbox_base, _run_subdir)

    def _prepare_text() -> str:
        """The preamble goes by the run's mode, too."""
        nonlocal outbox_subdir
        text, folder_named = _apply_preamble_named(
            bare_text,
            runner.engine,
            transport=getattr(runner, "transport", None),
            outbox_dir=_run_folder,
            outbox_base=_outbox_base,
        )
        # #1594 (a): not told its folder (preamble off, or a turn that skips
        # it): the flat outbox as before, with no isolation between runs.
        outbox_subdir = _run_subdir if folder_named else ""
        return text

    runner_text = _prepare_text()

    progress_tracker = ProgressTracker(engine=runner.engine, clock=clock)
    # rc4 (#271): seed trigger source into meta so the footer renders it.
    # The engine's own StartedEvent.meta merges onto this via note_event.
    # rc6 (#271 follow-up): also render `at:<token>` from /at-scheduled runs
    # with the alarm-clock icon — semantically a one-shot delayed cron.
    if context is not None and context.trigger_source:
        icon = (
            "\N{ALARM CLOCK}"
            if context.trigger_source.startswith(("cron:", "at:"))
            else "\N{HIGH VOLTAGE SIGN}"
        )
        progress_tracker.meta = {"trigger": f"{icon} {context.trigger_source}"}
    # #1155: seed the model Untether passes the engine, so a final that
    # comes before the engine's first StartedEvent (an OpenCode "Model not
    # found" error, a Pi run cancelled before any output) still names it in
    # the footer. The engine's own StartedEvent.meta merges over this.
    if passed_model := _passed_model(runner):
        progress_tracker.meta = {**(progress_tracker.meta or {}), "model": passed_model}
    # #1529: likewise the permission mode (agy's bad model fails before init).
    if passed_mode := _passed_mode(runner):
        progress_tracker.meta = {
            **(progress_tracker.meta or {}),
            "permissionMode": passed_mode,
        }

    _note_held_mode(progress_tracker, incoming.channel_id, incoming.message_id)

    # #269: refresh progress settings on the default presenter so edits
    # to [progress].max_actions / [progress].verbosity in untether.toml
    # apply on the next run. Per-chat /verbose overrides downstream of
    # _resolve_presenter() construct a fresh formatter from these refreshed
    # values, so the override picks up the new defaults too.
    progress_cfg = _refresh_progress_settings(cfg.presenter)

    # Resolve effective presenter: check for per-chat verbose override
    effective_presenter = _resolve_presenter(cfg.presenter, incoming.channel_id)

    user_ref = MessageRef(
        channel_id=incoming.channel_id,
        message_id=incoming.message_id,
    )
    # #1082: the run is visible to /cancel and /new from here, not only once
    # its progress message exists — that send can wait seconds behind
    # group-chat pacing, and a /cancel then answered "nothing running" while
    # the run went ahead. Until then it is keyed by the queued placeholder
    # (the card the user sees) or, for a fresh run, the user's own message.
    running_task: RunningTask | None = None
    starting_ref: MessageRef | None = None
    if running_tasks is not None:
        running_task = RunningTask(
            context=context, thread_id=incoming.thread_id, engine=runner.engine
        )
        starting_ref = progress_ref or MessageRef(
            channel_id=incoming.channel_id,
            message_id=incoming.message_id,
            thread_id=incoming.thread_id,
        )
        running_tasks[starting_ref] = running_task

    async def _send_starting_card() -> ProgressMessageState:
        return await send_initial_progress(
            cfg,
            channel_id=incoming.channel_id,
            reply_to=user_ref,
            label="starting",
            tracker=progress_tracker,
            progress_ref=progress_ref,
            resume_formatter=runner.format_resume,
            context_line=context_line,
            thread_id=incoming.thread_id,
            trigger=unattended_trigger(context),  # #1515
        )

    # #1716: a run that already has its "queued" placeholder starts at once;
    # ``_show_starting`` edits that card beside the launch. Only a run with no
    # card (a fresh prompt, a cron) waits here, for its message id.
    has_placeholder = progress_ref is not None
    last_rendered: RenderedMessage | None = None
    if not has_placeholder:
        sent = False
        try:
            progress_state = await _send_starting_card()
            sent = True
        finally:
            if running_task is not None and running_tasks is not None:
                if running_tasks.get(starting_ref) is running_task:
                    running_tasks.pop(starting_ref, None)
                if not sent:
                    # Anyone waiting on this run (a reply routed to it) moves on.
                    running_task.done.set()
                    running_task.session_free.set()
        progress_ref = progress_state.ref
        last_rendered = progress_state.last_rendered

    edits = ProgressEdits(
        transport=cfg.transport,
        presenter=effective_presenter,
        channel_id=incoming.channel_id,
        progress_ref=progress_ref,
        tracker=progress_tracker,
        started_at=started_at,
        clock=clock,
        last_rendered=last_rendered,
        resume_formatter=runner.format_resume,
        context_line=context_line,
        thread_id=incoming.thread_id,
        # #269: read live each run so edits to [progress].min_render_interval
        # apply on the next message without restart. cfg.min_render_interval
        # is the startup snapshot and only used as fallback if the live load
        # fails.
        min_render_interval=progress_cfg.min_render_interval,
    )
    # #1082: from the start-up key to the run's progress message. #1284:
    # with no progress message the run stays under its start-up key, so
    # /cancel and the stall watchdog still reach it.
    task_ref = progress_ref or starting_ref
    if running_task is not None and running_tasks is not None and task_ref:
        running_task.edits = edits
        running_tasks[task_ref] = running_task

    # Apply watchdog settings to runner and edits
    edits.run_level = True
    watchdog = _load_watchdog_settings()

    def _configure_edits(target: ProgressEdits) -> None:
        # #776: shared by the run's edits and each follow-up turn's edits.
        if watchdog is None:
            return
        target._stall_repeat_seconds = watchdog.stall_repeat_seconds
        target._STALL_THRESHOLD_TOOL = watchdog.tool_timeout
        target._STALL_THRESHOLD_MCP_TOOL = watchdog.mcp_tool_timeout
        target._STALL_THRESHOLD_SUBAGENT = watchdog.subagent_timeout
        target._stuck_after_tool_result_enabled = (
            watchdog.detect_stuck_after_tool_result
        )
        target._stuck_after_tool_result_timeout = (
            watchdog.stuck_after_tool_result_timeout
        )
        target._stuck_after_tool_result_recovery_enabled = (
            watchdog.stuck_after_tool_result_recovery_enabled
        )
        target._stuck_after_tool_result_recovery_delay = (
            watchdog.stuck_after_tool_result_recovery_delay
        )
        target._bash_grace_seconds = watchdog.bash_grace_seconds
        target._detect_unanswerable = watchdog.detect_unanswerable_control_requests
        target._cli_probe = watchdog.control_request_cli_probe

    if watchdog is not None:
        edits._stall_repeat_seconds = watchdog.stall_repeat_seconds
        edits._STALL_THRESHOLD_TOOL = watchdog.tool_timeout
        edits._STALL_THRESHOLD_MCP_TOOL = watchdog.mcp_tool_timeout
        edits._STALL_THRESHOLD_SUBAGENT = watchdog.subagent_timeout
        # Stuck-after-tool_result detector (#322)
        edits._stuck_after_tool_result_enabled = watchdog.detect_stuck_after_tool_result
        edits._stuck_after_tool_result_timeout = (
            watchdog.stuck_after_tool_result_timeout
        )
        edits._stuck_after_tool_result_recovery_enabled = (
            watchdog.stuck_after_tool_result_recovery_enabled
        )
        edits._stuck_after_tool_result_recovery_delay = (
            watchdog.stuck_after_tool_result_recovery_delay
        )
        # #481: bash grace window for the stall_bash_grace_suppressed branch.
        edits._bash_grace_seconds = watchdog.bash_grace_seconds
        # #684: kill switch for the detect-only unanswerable canary.
        edits._detect_unanswerable = watchdog.detect_unanswerable_control_requests
        edits._cli_probe = watchdog.control_request_cli_probe  # #837
        if hasattr(runner, "_LIVENESS_TIMEOUT_SECONDS"):
            runner._LIVENESS_TIMEOUT_SECONDS = watchdog.liveness_timeout
        if hasattr(runner, "_stall_auto_kill"):
            runner._stall_auto_kill = watchdog.stall_auto_kill
        # #590: post-exit orphan sweep toggle.
        if hasattr(runner, "_reap_orphans"):
            runner._reap_orphans = watchdog.reap_orphans

    # #481: heartbeat tick cadence — drives the long-running-action elapsed
    # tail and the post-result closing-message poller. Read live so config
    # reloads pick up new values on the next message (matches min_render_interval
    # pattern above).
    edits._heartbeat_interval = progress_cfg.heartbeat_interval

    # ── #777 live background-task status ──────────────────────────────────
    def _bg_tasks() -> list[Any]:
        # The run's own native task map (Claude, and Antigravity since #978);
        # empty for engines whose state has none.
        tasks = getattr(getattr(edits.stream, "engine_state", None), "tasks", None)
        return list(tasks.values()) if isinstance(tasks, dict) else []

    if progress_cfg.show_background_tasks:
        _bg_max_rows = progress_cfg.background_tasks_max_rows
        edits.background_provider = lambda: render_background_block(
            _bg_tasks(),
            now=time.monotonic(),
            max_rows=_bg_max_rows,
            note=_engine_note(edits.stream, "background_hold_note"),
        )
    _bg_count_token = register_live_count_source(
        incoming.channel_id, lambda: len(live_shown(_bg_tasks()))
    )

    # #591: early final-answer delivery. The answer exists the moment the
    # CompletedEvent arrives, but the run generator may not return for up to
    # the post-result limbo window (MCP children holding the subprocess open
    # — historically up to 600 s of dead wall-clock, and one answer lost
    # entirely to a user /cancel of an already-completed run). This closure
    # performs the final assembly + send. It is invoked from inside
    # run_runner_with_cancel the moment a successful result arrives and —
    # when that early path did not run or failed — from the post-return
    # flow below. ``final_delivery["sent"]`` keeps the two paths idempotent.
    final_delivery = {"sent": False}
    # #1123: the run's triggers_runs.jsonl line is written once. #1412: the
    # first result's line is held while a live session still holds background
    # work under a time limit (``deferred``), so a limit that stops that work
    # records ``max_elapsed``; otherwise it is written when the run ends.
    journal_state: dict[str, Any] = {"written": False, "deferred": None}

    def _journal(outcome: str, *, ok: bool, **fields: Any) -> None:
        if journal_state["written"] or not (context and context.trigger_source):
            return
        journal_state["written"] = True
        from .triggers.journal import record_run

        # #1553: cancelled, time-limited and failed runs pass no model of their own.
        fields.setdefault(
            "model", _model_log_fields(progress_tracker.meta).get("model")
        )
        record_run(context, outcome=outcome, ok=ok, engine=runner.engine, **fields)

    # #596: set by _deliver_final when an empty-result no-op resume is detected
    # and eligible for a single automatic resend. Read by the post-return
    # auto-resend block below (independent of final_delivery["sent"], since the
    # "↻ retrying" notice IS delivered).
    empty_resume = {"pending": False}

    def _release_progress(ref: MessageRef | None, *, reason: str) -> None:
        """#810: drop *ref*'s progress-persistence entry.

        Every way out of this run — final, wake-ack fold, error, cancel and
        the recovery re-entries — releases here, so a later restart's orphan
        cleanup never relabels a correctly rendered message as "interrupted
        by restart". Call it only AFTER the final / cancel render has been
        sent: releasing earlier reopens the #149 orphan window (see the note
        at the end of ``ProgressEdits.delete_ephemeral``). Idempotent — an
        already-released or never-registered key is a silent no-op.
        """
        if ref is None or _PROGRESS_PERSISTENCE_PATH is None:
            return
        from .telegram.progress_persistence import unregister_progress

        session_key = f"{incoming.channel_id}:{ref.message_id}"
        if unregister_progress(_PROGRESS_PERSISTENCE_PATH, session_key):
            logger.debug(
                "progress_persistence.released",
                reason=reason,
                channel_id=incoming.channel_id,
                message_id=ref.message_id,
            )

    # #1792: the run's own result is accounted once, however often its
    # delivery is tried (a turn keeps its own in ``_TurnCtx.accounting``).
    run_accounting: _CompletionAccounting | None = None

    # #896: this run's cumulative spend (every turn of a live session) and,
    # once "Stop at limit" fires, the session to close after delivery.
    budget_stop: dict[str, Any] = {
        "run_cost": 0.0,
        "run_turns": 0,  # #1125
        "sid": None,
        "closed": False,
        "told": False,  # #1877: the reply is out, so its notices may follow
        "held": [],
    }

    async def _budget_stop_close(*, delivered: bool = True) -> None:
        """#896: end the live session that passed the budget, before its reply
        is sent (#1877: Telegram can take long, and Claude could start another
        turn). Only at idle — a turn already running is never cut; the next
        turn boundary retries. The notices wait for the reply."""
        if budget_stop["sid"] is None:
            return
        if not budget_stop["closed"]:
            await _budget_stop_close_now(budget_stop["sid"])
        if delivered:
            budget_stop["told"] = True
            held, budget_stop["held"] = budget_stop["held"], []
            for notice in held:
                await _queue_live_notice(*notice)

    async def _budget_stop_close_now(sid: str) -> None:
        from .budget_gate import BUDGET_STOP_REASON
        from .runners.claude import close_live_session

        try:
            closed = await close_live_session(
                sid, BUDGET_STOP_REASON, notice=True, only_if_idle=True
            )
        except Exception:  # noqa: BLE001 — never break delivery
            logger.warning("cost_budget.session_close_failed", exc_info=True)
            return
        budget_stop["closed"] = closed
        logger.info("cost_budget.session_closed", session_id=sid, closed=closed)

    def _account_completion(
        completed: CompletedEvent,
        final_resume: ResumeToken | None,
        *,
        turn: _TurnCtx | None,
        elapsed_s: float,
        answer_len: int,
        defer_journal: bool = False,
    ) -> _CompletionAccounting:
        """#806: the accounting every delivered result owes, whatever it
        renders as — the #778 session-cost delta (and its ledger write), the
        daily total / budget check, ``cost.run_outlier``, the
        ``runner.completed`` log and /stats. Shared by ``_deliver_final`` and
        the aborted-turn path, which renders ``cancelled`` instead of a final
        but still spent money."""
        nonlocal run_accounting
        done = turn.accounting if turn is not None else run_accounting
        if done is not None:
            logger.debug("completion.already_accounted", turn=turn.turn if turn else 1)
            return done
        t_tracker = turn.tracker if turn is not None else progress_tracker
        resume_value = final_resume.value if final_resume is not None else None
        # #778: Claude's total_cost_usd is cumulative per session (across
        # --resume and across a live session's turns) — cost consumers below
        # read the per-run / per-turn delta instead.
        run_usage = _apply_cost_delta(
            runner.engine,
            resume_value,
            completed.usage,
            resumed=turn is not None or resume_token is not None,
        )
        cost_usage = run_usage
        # #419: Codex token usage is a running thread total — same delta
        # treatment, same exactly-once point (#806).
        run_usage = _apply_token_delta(
            runner.engine,
            resume_value,
            run_usage,
            resumed=turn is not None or resume_token is not None,
        )
        usage_log: dict[str, object] = {}
        if (
            cost_usage
            and cost_usage is not completed.usage
            and "total_cost_usd" in cost_usage
        ):
            usage_log["turn_cost_usd"] = cost_usage.get("total_cost_usd")
        if completed.usage:
            for key in ("num_turns", "total_cost_usd", "duration_api_ms"):
                val = completed.usage.get(key)
                if val is not None:
                    usage_log[key] = val
        if run_usage:
            for key in ("input_tokens", "output_tokens", "token_delta_source"):
                val = run_usage.get(key)
                if val is not None:
                    usage_log[key] = val
        # #819: the context-window use at the result.
        ctx_usage = (completed.usage or {}).get("context")
        if isinstance(ctx_usage, dict) and isinstance(ctx_usage.get("pct"), int):
            usage_log["context_pct"] = ctx_usage["pct"]
        # #819: compactions in this run / turn.
        if (compaction := _compaction_usage(completed.usage)) is not None:
            usage_log["compactions"] = compaction.get("count")
            usage_log["compaction_trigger"] = compaction.get("trigger")
        # #1182: the session's count so far (seeded from the ledger).
        if t_tracker.compactions > 0:
            usage_log["session_compactions"] = t_tracker.compactions
        # #1123: this result's throttling (Claude reports a per-result delta).
        throttle = (completed.usage or {}).get("throttle")
        if isinstance(throttle, dict):
            usage_log.update(throttle)
        logger.info(
            "runner.completed",
            ok=completed.ok,
            error=completed.error,
            answer_len=answer_len,
            elapsed_s=round(elapsed_s, 2),
            action_count=t_tracker.action_count,
            resume=resume_value,
            **usage_log,
            # #695: per-run model attribution. Also gives the cost fields
            # above something to attribute to — `total_cost_usd` was
            # previously logged with no record of which model produced it.
            **_model_log_fields(t_tracker.meta),
        )
        journal_fields: dict[str, Any] | None = None
        if turn is None:
            # #1123: the run's first result is its journal line; a live
            # session's later turns are human follow-ups or wake turns.
            journal_fields = {
                "outcome": trigger_journal_outcome(
                    completed.usage,
                    ok=completed.ok,
                    stop_reason=running_task.stop_reason if running_task else None,
                ),
                "ok": bool(completed.ok),
                "error": completed.error,
                "session_id": resume_value,
                "model": _model_log_fields(t_tracker.meta).get("model"),
                "elapsed_s": elapsed_s,
                "usage": {
                    **(completed.usage or {}),
                    "total_cost_usd": (cost_usage or {}).get("total_cost_usd"),
                },
            }
            if defer_journal:
                pass
            elif (
                running_task is not None
                and running_task.context is not None
                and running_task.context.max_elapsed_s is not None
                and stream_holds_background(edits.stream)
            ):
                journal_state["deferred"] = journal_fields
            else:
                _journal(**journal_fields)
        # Record session stats for /stats command
        from .session_stats import record_run as _record_stats_run

        _record_stats_run(
            engine=runner.engine,
            actions=t_tracker.action_count,
            duration_ms=int(elapsed_s * 1000),
            triggered=bool(context and context.trigger_source),
        )
        # Records the daily total (record_run_cost) as well as checking it.
        # #1323: the per-run alert reads the same run total as Stop at limit.
        alert_text, alert = _check_cost_budget(
            run_usage, run_cost=_add_budget_run_cost(budget_stop, run_usage)
        )
        acct = _CompletionAccounting(
            resume_value=resume_value,
            run_usage=run_usage,
            cost_alert_text=alert_text,
            cost_alert=alert,
            outlier_text=_check_run_cost_outlier(run_usage),
            budget_stop_text=_note_budget_run_cost(
                budget_stop, engine=runner.engine, session_id=resume_value
            ),
            journal_fields=journal_fields,
        )
        if turn is not None:
            turn.accounting = acct
        else:
            run_accounting = acct
        return acct

    async def _deliver_final(
        completed: CompletedEvent,
        run_outcome: RunOutcome,
        *,
        turn: _TurnCtx | None = None,
    ) -> None:
        # #776: ``turn`` is a follow-up turn of a live session (its own
        # tracker / progress message / anchor / header); None is the run
        # itself and behaves exactly as before.
        if turn is None:
            # #1716: let a starting card still on its way settle first, as it
            # may change ``progress_ref`` (read below).
            await edits.stop_repaints()
        delivery = turn.delivery if turn is not None else final_delivery
        t_tracker = turn.tracker if turn is not None else progress_tracker
        t_edits = turn.edits if turn is not None else edits
        t_progress_ref = turn.progress_ref if turn is not None else progress_ref
        t_reply_to = turn.reply_to if turn is not None else user_ref
        # #1927: a run its engine stopped at the trigger's limit always pushes,
        # as one the bridge stopped does (#1412).
        t_notify = (
            turn.notify
            if turn is not None
            else cfg.final_notify
            or (completed.usage or {}).get("limit") == "max_elapsed"
        )
        # Idempotence: the early path and the post-return path can both
        # reach here; only the first delivery wins.
        if delivery["sent"]:
            return
        run_ok = completed.ok
        run_error = completed.error
        elapsed_final = clock() - (turn.started_at if turn is not None else started_at)

        # #510: ``completed.answer`` already has the #508 ExitPlanMode
        # plan-body prepend applied at the runner level (claude.py, on the
        # per-stream path). The previous bridge-side prepend read
        # ``runner.current_stream`` — a shared singleton on the ClaudeRunner
        # — and leaked one chat's plan body into another concurrent chat's
        # final answer.
        final_answer = completed.answer
        # #814: a safeguard stop is never an error; a not-retried stop with
        # no answer gets an explanation instead of an empty body.
        safeguard = _safeguard_usage(completed.usage)
        unattended = _unattended_usage(completed.usage)  # #835
        if (
            safeguard is not None
            and safeguard.get("outcome") == "not_retried"
            and not final_answer.strip()
        ):
            final_answer = _safeguard_empty_body(safeguard)

        # Auto-clear broken session: if a resumed run failed with 0 turns,
        # clear the saved session so the next message starts fresh.
        # #838: a pre-spawn guard block (RAM / concurrency) never ran the
        # engine, so the saved session is fine — keep it.
        _blocked = prespawn_blocked_reason(completed.usage)
        _session_auto_cleared = False
        _stale_resume_kept = False
        if (
            turn is None
            and run_ok is False
            and resume_token is not None
            and on_resume_failed is not None
            and _blocked is not None
        ):
            logger.info(
                "session.auto_clear_skipped",
                reason="prespawn_blocked",
                blocked=_blocked,
                engine=resume_token.engine,
                resume=resume_token.value,
            )
        elif (
            turn is None
            and run_ok is False
            and resume_token is not None
            and on_resume_failed is not None
            and resume_token.is_continue
        ):
            # #1039: a /continue token names no session — the engine (or, for
            # Antigravity, its last-conversations file) picked one. Its
            # failure says nothing about the chat's saved session, which
            # ``on_resume_failed`` would clear by engine.
            logger.info(
                "session.auto_clear_skipped",
                reason="continue_token",
                engine=resume_token.engine,
            )
        elif (
            turn is None
            and run_ok is False
            and resume_token is not None
            and on_resume_failed is not None
        ):
            if _resume_failure_clears_session(
                resume_token.engine, completed.usage, run_error
            ):
                try:
                    # #1052: the callback says whether it removed anything
                    # (``None`` = a caller that doesn't report; assume it
                    # did). A stale resume line for another session leaves
                    # the chat's saved session alone, so no notice either.
                    cleared = await on_resume_failed(resume_token)
                    if cleared is False:
                        _stale_resume_kept = True
                        logger.info(
                            "session.auto_clear_skipped",
                            reason="not_saved_session",
                            engine=resume_token.engine,
                            resume=resume_token.value,
                        )
                    else:
                        logger.info(
                            "session.auto_cleared",
                            engine=resume_token.engine,
                            resume=resume_token.value,
                        )
                        _session_auto_cleared = True
                except Exception:  # noqa: BLE001
                    logger.debug("session.auto_clear_failed", exc_info=True)
            else:
                # #952: a non-resume failure (bad model, auth, rate limit)
                # on an engine that reports no turn count — keep the session.
                logger.info(
                    "session.auto_clear_skipped",
                    reason="not_resume_failure",
                    engine=resume_token.engine,
                    resume=resume_token.value,
                )

        # #1047: a refusal that is an answer, not a failure — its text alone.
        plain_refusal = (
            turn is None
            and run_ok is False
            and bool(run_error)
            and _plain_prespawn_refusal(completed.usage) is not None
        )
        if plain_refusal:
            final_answer = redact_url_secrets(str(run_error))
        elif run_ok is False and run_error:
            raw_error = str(run_error)
            # #1151: the card shows the engine's error text with URL userinfo
            # and query values masked (a model id the user set, a provider's
            # callback link). The hint and the resume checks read the raw
            # text; the ``runner.completed`` log has its own redaction.
            # #1196: credential-shaped tokens (``sk-…``, Bearer) are masked too.
            shown_error = redact_error_secrets(raw_error)
            # #887: the hint depends on why the session ended and on whether
            # the run had any turns, not just on the error text.
            hint = _run_error_hint(
                raw_error,
                usage=completed.usage,
                close_reason=getattr(
                    getattr(edits.stream, "engine_state", None),
                    "live_close_reason",
                    None,
                ),
            )
            if _stale_resume_kept and hint != _SESSION_OTHER_PROJECT_HINT:
                hint = _STALE_RESUME_HINT
            # #1168: the saved session was cleared, and the card says so —
            # don't also tell the user to send /new.
            if _session_auto_cleared and hint == _SESSION_NOT_LOADED_HINT:
                hint = _SESSION_NOT_LOADED_CLEARED_HINT
            elif _session_auto_cleared and hint == _SESSION_NOT_FOUND_HINT:
                hint = _SESSION_NOT_FOUND_CLEARED_HINT
            elif _session_auto_cleared and hint == _CLI_EXIT_HINT:
                # #1439: the cleared notice is the next step, as for the
                # fallback (this hint is the fallback plus "the CLI exited").
                hint = None
            # #1196: every error card names a next step. A cleared session's
            # notice is its own ("your next message starts a new session").
            # #1439: so is a refusal or error Untether wrote with its own next
            # step (any pre-spawn block, ``ERROR_EXPLAINED_KEY``) — "send
            # your message again" can't help there.
            if (
                not hint
                and not _session_auto_cleared
                and not (completed.usage or {}).get("user_stopped")
                and not (completed.usage or {}).get(ERROR_EXPLAINED_KEY)
                and prespawn_blocked_reason(completed.usage) is None
            ):
                hint = FALLBACK_HINT
            if final_answer.strip():
                # Deduplicate: if the answer already starts with the error's
                # first line (common when runner sets both answer and error
                # from the same source, e.g. Claude Code subscription
                # limits), only append the diagnostic context and hint — not
                # the repeated summary.
                error_head = raw_error.split("\n", 1)[0].strip()
                answer_head = final_answer.strip().split("\n", 1)[0].strip()
                if error_head and error_head == answer_head:
                    # #1151: here the answer IS the error text (OpenCode with
                    # no assistant text, a Claude error result) — mask it too.
                    _, _, remainder = shown_error.partition("\n")
                    parts: list[str] = [redact_error_secrets(final_answer)]
                    if hint:
                        parts.append(f"\N{ELECTRIC LIGHT BULB} {hint}")
                    if remainder.strip():
                        parts.append(f"```\n{remainder.strip()}\n```")
                    final_answer = "\n\n".join(parts)
                else:
                    if hint:
                        error_text = (
                            f"\N{ELECTRIC LIGHT BULB} {hint}\n\n```\n{shown_error}\n```"
                        )
                    else:
                        error_text = f"```\n{shown_error}\n```"
                    final_answer = f"{final_answer}\n\n{error_text}"
            else:
                if hint:
                    final_answer = (
                        f"\N{ELECTRIC LIGHT BULB} {hint}\n\n```\n{shown_error}\n```"
                    )
                else:
                    final_answer = f"```\n{shown_error}\n```"
        if _session_auto_cleared:
            # #952: say so — the card's resume line still names the old session.
            final_answer = f"{final_answer}\n\n{_SESSION_CLEARED_NOTICE}".lstrip()

        # #596: a 0-turn / $0 / empty-answer completion with ok=True is a
        # no-op resume (upstream: the resumed session considers itself
        # complete and emits an immediate empty result). Previously this
        # rendered a bare "error"-labelled header with no body — the user
        # got silence and had to re-nudge manually. Surface it explicitly.
        # Missing usage keys default to 1 (non-anomalous) — only an engine
        # that EXPLICITLY reported zero turns and zero API time qualifies;
        # engines without usage reporting never trip this.
        # #819: a successful manual /compact is 0-turn / 0-ms / empty by
        # design — exempt it (narrowly, see _compaction_manual_success). The
        # anomaly is decided on the raw answer; the compaction body is only
        # filled in after it.
        compaction_ok = _compaction_manual_success(completed.usage)
        empty_result_anomaly = False
        zero_work = bool(
            completed.usage
            and (completed.usage.get("num_turns", 1) or 0) == 0
            and (completed.usage.get("duration_api_ms", 1) or 0) == 0
        )
        if (
            turn is None
            and run_ok is True
            and not run_outcome.cancelled
            and not final_answer.strip()
            and zero_work
            and not compaction_ok
        ):
            empty_result_anomaly = True
            # #631 (W5-diag): derive WHY the anomaly branch will or will not
            # auto-recover. Checks the same four conditions the eligibility
            # test below ANDs together, but in priority order (most specific
            # diagnostic first) rather than the AND's structural order — a
            # retry that ran FRESH (unresumed) after exhausting its one shot
            # has BOTH resume_token is None and _empty_resent_count >= 1
            # true, and "counter_exhausted" is the more useful signal than
            # "no_token" in that case. "fresh"/"legacy_same_session" mean
            # recovery IS armed; the other values explain why it is not. The
            # fresh-vs-legacy split mirrors — without moving — the W1
            # decision made later in the post-return auto-resend block: same
            # settings object, same poison-token derivation
            # (completed.resume or run_outcome.resume or resume_token).
            _resend_settings = _load_auto_continue_settings()
            if not _resend_settings.resend_empty_resume:
                _resend_reason = "disabled"
            elif _empty_resent_count >= 1:
                _resend_reason = "counter_exhausted"
            elif not bool(incoming.text and incoming.text.strip()):
                _resend_reason = "blank_input"
            elif resume_token is None:
                _resend_reason = "no_token"
            else:
                _poison_for_log = completed.resume or run_outcome.resume or resume_token
                _resend_reason = (
                    "fresh"
                    if (
                        _resend_settings.empty_resume_fresh
                        and _poison_for_log is not None
                    )
                    else "legacy_same_session"
                )
            _es = edits.stream
            # #631 (Fix 1): whether the resumed token was ALREADY known-
            # quarantined at the moment this anomaly fired. Under normal
            # control flow this is always False — the W2 entry-divert check
            # earlier in handle_message redirects an already-quarantined
            # resume_token to a fresh session before any run happens — so a
            # True here is evidence of a TOCTOU race (e.g. a concurrent
            # handle_message call for the same session id quarantined it
            # mid-run) and gives the fleet-correlation query persisted
            # prior-run memory. Computed defensively: _qstore may be None if
            # resolution failed earlier, and the store call itself must
            # never break diagnostic logging.
            try:
                _poison_was_quarantined = (
                    _qstore.is_quarantined(runner.engine, resume_token.value)
                    if (resume_token is not None and _qstore is not None)
                    else False
                )
            except Exception:  # noqa: BLE001
                logger.debug("session.quarantine_check_failed", exc_info=True)
                _poison_was_quarantined = None
            logger.warning(
                "runner.empty_result",
                engine=runner.engine,
                resume=(completed.resume or run_outcome.resume).value
                if (completed.resume or run_outcome.resume)
                else None,
                was_resume=resume_token is not None,
                raw_subtype=(completed.usage or {}).get("subtype"),
                is_error=run_ok is False,
                proc_returncode=_es.proc_returncode if _es else None,
                # #631 (Fix 1): renamed from sigterm_sent/background_observed
                # — these fields only ever describe the CURRENT (empty) run's
                # stream, never the prior (poisoned) run where the
                # interesting facts actually live; the old names read as if
                # they might cover both.
                sigterm_sent_this_run=bool(_es and _es.sigterm_sent),
                background_observed_this_run=bool(_es and _es.background_observed),
                poison_was_quarantined=_poison_was_quarantined,
                resend_eligible_reason=_resend_reason,
            )
            # #596: auto-resend the original prompt once (same session)
            # instead of asking the user to re-nudge. Eligible only on a
            # resume with a non-empty original prompt, gated by the
            # single-shot ``_empty_resent_count`` so a retry that is ALSO
            # empty falls through to the manual-resend notice below.
            if _resend_reason in ("fresh", "legacy_same_session"):
                empty_resume["pending"] = True
                final_answer = (
                    "\N{ANTICLOCKWISE DOWNWARDS AND UPWARDS OPEN CIRCLE ARROWS} "
                    "engine returned an empty result on resume — retrying your "
                    "message automatically…"
                )
            else:
                final_answer = (
                    "\N{WARNING SIGN} The engine returned an empty result with "
                    "no work done \N{EM DASH} the resumed session may consider "
                    "itself finished. Send your message again, or start fresh "
                    "with /new."
                )

        if (
            compaction_ok
            and run_ok is True
            and not run_outcome.cancelled
            and not final_answer.strip()
        ):
            final_answer = _compaction_empty_body(
                _compaction_usage(completed.usage) or {}
            )

        # #632 (W2): a run that completed with real work proves the session
        # is healthy — clear any forced-teardown quarantine marker for the
        # session id it reports so a reused session id is never stuck
        # fresh-only forever. ``num_turns`` must be explicitly truthy: this
        # naturally excludes the #596 empty_result_anomaly zero-turn case
        # above, and engines that never report usage at all never clear.
        if (
            run_ok is True
            and not run_outcome.cancelled
            and (completed.usage or {}).get("num_turns", 0)
        ):
            _healthy_sid = completed.resume or run_outcome.resume
            if _healthy_sid is not None and _qstore is not None:
                try:
                    _qstore.clear(runner.engine, _healthy_sid.value)
                except Exception:  # noqa: BLE001 — a store failure must
                    # never break final-message delivery.
                    logger.debug("session.quarantine_clear_failed", exc_info=True)

        # #1719: a run that did its work but sent no final text (Pi, OpenCode)
        # succeeded. A #596 zero-work result and a stopped run did not.
        no_final_text = (
            run_ok is True
            and not run_outcome.cancelled
            and not final_answer.strip()
            and not zero_work
            and (running_task is None or running_task.stop_reason is None)
        )
        status = (
            "error"
            if run_ok is False
            # An auto-resend in flight is a transient retry, not an error.
            else (
                "done"
                if (empty_result_anomaly and empty_resume["pending"])
                else "error"
                if empty_result_anomaly
                else ("done" if final_answer.strip() or no_final_text else "error")
            )
        )
        final_resume = completed.resume or run_outcome.resume
        # #1220: a trigger's opt-in quiet end — only a clean, successful
        # first result whose answer opens with the sentinel, with nothing
        # else to show (no denial, safeguard, time limit or outbox file).
        quiet_line = (
            quiet_end_line(completed.answer, context.quiet_sentinel)
            if turn is None
            and context is not None
            and context.quiet_sentinel
            and run_ok is True
            and status == "done"
            and not run_outcome.cancelled
            and not empty_result_anomaly
            and safeguard is None
            and unattended is None
            and not plain_refusal
            and (running_task is None or running_task.stop_reason is None)
            else None
        )
        if quiet_line is not None and outbox_has_files(
            cfg, run_outbox_since, outbox_subdir
        ):
            quiet_line = None
        acct = _account_completion(
            completed,
            final_resume,
            turn=turn,
            elapsed_s=elapsed_final,
            answer_len=len(final_answer or ""),
            defer_journal=quiet_line is not None,
        )
        await _budget_stop_close(delivered=False)
        if quiet_line is not None:
            quiet = (
                acct.cost_alert is None
                and not acct.outlier_text
                and not acct.budget_stop_text
                and await _quiet_end(t_edits, t_progress_ref)
            )
            if acct.journal_fields is not None:
                _journal(
                    **acct.journal_fields,
                    quiet=quiet,
                    quiet_line=quiet_line if quiet else None,
                )
            if quiet:
                delivery["sent"] = True
                if running_task is not None:
                    running_task.final_sent = True
                _release_progress(t_progress_ref, reason="quiet")
                return
        resume_value = acct.resume_value
        run_usage = acct.run_usage
        sync_resume_token(t_tracker, final_resume)
        if _stale_resume_kept:
            # #1070: the footer must not offer the session that just failed
            # to load — replying to it would fail again. With no resume line
            # a reply carries on in the chat's saved session.
            t_tracker.resume = None

        # Post-outline guidance: if the session was outline-pending (user
        # clicked "Pause & Outline Plan" but Claude Code ended the run
        # instead of calling ExitPlanMode), append resume instructions so
        # the user knows how to proceed.
        if runner.engine == "claude" and resume_value:
            from .runners.claude import _OUTLINE_PENDING

            if (
                resume_value in _OUTLINE_PENDING
                and final_answer
                and final_answer.strip()
            ):
                final_answer += (
                    "\n\n---\n"
                    "Claude stopped without asking you to approve a plan. Reply "
                    '"go ahead" to get the plan with its buttons, or say what '
                    "to change."
                )

        if (
            no_final_text
            # A decision card or outbox files stand in for the text.
            and review_card(completed.usage) is None
            and not outbox_has_files(cfg, run_outbox_since, outbox_subdir)
        ):
            final_answer = _NO_FINAL_TEXT

        if turn is not None and turn.header:
            final_answer = (
                f"{turn.header}\n\n{final_answer}"
                if final_answer.strip()
                else turn.header
            )

        state = _card_snapshot(
            t_tracker,
            resume_formatter=runner.format_resume,
            context_line=context_line,
        )
        if turn is not None and run_ok is True and _show_info_line():
            # #798: the #333 footer marker. The runner only emits it on the
            # run's first result, so a live follow-up / wake turn adds it
            # here — to the final's snapshot only: the turn's tracker (read
            # by its still-running progress edits) never carries it.
            state = replace(
                state,
                meta_line=format_meta_line(
                    {**(t_tracker.meta or {}), "complete": TURN_COMPLETE_MARKER}
                ),
            )
        final_presenter = effective_presenter
        decision_card = review_card(completed.usage)
        if decision_card is not None:
            # What the card is about is shown whole: never trimmed.
            whole = getattr(effective_presenter, "splitting", None)
            final_presenter = whole() if whole is not None else effective_presenter
        final_rendered = final_presenter.render_final(
            state,
            elapsed_s=elapsed_final,
            status=status,
            answer=final_answer,
        )

        # Load footer display config (global defaults + per-chat overrides)
        footer_cfg = _load_footer_settings()
        from .runners.run_options import get_run_options

        _footer_run_opts = get_run_options()

        # Append run cost footer with inline budget suffix
        _show_cost = footer_cfg.show_api_cost
        if _footer_run_opts and _footer_run_opts.show_api_cost is not None:
            _show_cost = _footer_run_opts.show_api_cost
        _cost_alert_text, _cost_alert_obj = acct.cost_alert_text, acct.cost_alert
        if _show_cost and run_ok is not False:
            cost_line = _format_run_cost(
                run_usage,
                thread_cumulative=(
                    usage_scope(runner.engine, run_usage).get("tokens")
                    == "thread_cumulative"
                ),
            )
            if cost_line:
                budget_suffix = (
                    _format_budget_suffix(_cost_alert_obj)
                    if _cost_alert_obj is not None
                    else ""
                )
                # #417 D9: 💰 implies money — a token-only footer uses 🔢.
                _cost_val = run_usage.get("total_cost_usd") if run_usage else None
                _prefix = (
                    "\U0001f4b0"
                    if isinstance(_cost_val, (int, float))
                    and not isinstance(_cost_val, bool)
                    else "\U0001f522"
                )
                # #770: footer lines go on the LAST chunk of a split final.
                final_rendered = _insert_footer_line(
                    final_rendered, f"\n{_prefix}{cost_line}{budget_suffix}"
                )
        elif _cost_alert_text:
            # Budget exceeded but cost display is off — show standalone alert
            final_rendered = _insert_footer_line(
                final_rendered, f"\n{_cost_alert_text}"
            )

        # #702: the outlier notice is deliberately NOT gated on `_show_cost` —
        # the operator with the most need to know is the one who turned the
        # footer off. Suppressed only when a budget alert already surfaced this
        # run's spend, so a configured budget doesn't produce two lines.
        _outlier_text = acct.outlier_text
        if _outlier_text and _cost_alert_obj is None:
            final_rendered = _insert_footer_line(final_rendered, f"\n{_outlier_text}")
        if acct.budget_stop_text:  # #896
            final_rendered = _insert_footer_line(
                final_rendered, f"\n{acct.budget_stop_text}"
            )
        if (
            turn is None
            and running_task is not None
            and running_task.stop_reason == "max_elapsed"
        ):
            # #1125: the interrupted turn's own result reached the chat.
            final_rendered = _insert_footer_line(
                final_rendered, f"\n{_TIME_LIMIT_FOOTER}"
            )

        if safeguard is not None:
            final_rendered = _insert_footer_line(
                final_rendered,
                _safeguard_footer(
                    safeguard,
                    f"{runner.engine}:{resume_value}" if resume_value else None,
                ),
            )

        if unattended is not None:
            final_rendered = _insert_footer_line(
                final_rendered,
                _unattended_footer(unattended),
                code=str(unattended.get("trigger") or "") or None,  # #1638
            )

        # #1551, #1880: why the Codex session can't write, and /new.
        for note in (completed.usage or {}).get("session_notes") or ():
            final_rendered = _insert_footer_line(
                final_rendered, "\n" + note.replace("`", "")
            )

        if (completed.usage or {}).get("project_config_untrusted") is True:
            final_rendered = _insert_footer_line(
                final_rendered, _UNTRUSTED_PROJECT_FOOTER
            )

        if plain_refusal:
            # #1047: the refusal's own text replaces the card — no header,
            # resume line or footers (nothing ran), and no Cancel button.
            refusal_text, refusal_entities = _code_span_entities(final_answer)
            refusal_extra: dict[str, Any] = {
                "reply_markup": {"inline_keyboard": _prespawn_buttons(completed.usage)}
            }
            if refusal_entities:
                refusal_extra["entities"] = refusal_entities
            final_rendered = RenderedMessage(text=refusal_text, extra=refusal_extra)
        else:
            # Append the engine's subscription-usage footer (Claude, Antigravity)
            final_rendered = await _append_subscription_footer(
                runner,
                final_rendered,
                footer_cfg,
                engine_state=getattr(edits.stream, "engine_state", None),
            )

        logger.debug(
            "handle.final.rendered",
            rendered=final_rendered.text,
            status=status,
        )

        if turn is not None and run_ok is True:
            # #890: a turn got through, so the limit has lifted — the next
            # cap starts afresh (cleared before the fold below returns early).
            capped_wake_error.clear()
        # #785 part 2: a short "ack" wake turn is folded into the background
        # status message (an edit — no new message, no push). Accounting
        # above has already run; only the send is replaced.
        if (
            turn is not None
            and _cost_alert_obj is None
            and not _outlier_text
            # #814: a stopped response always gets its own message.
            and safeguard is None
            and not acct.budget_stop_text  # #896: the stop line is seen
            and await _fold_wake_turn(turn, completed)
        ):
            delivery["sent"] = True
            if t_edits is not None:
                await t_edits.stop_repaints()
            if t_progress_ref is not None:
                with contextlib.suppress(Exception), message_kind("progress"):
                    await cfg.transport.delete(ref=t_progress_ref)
                _release_progress(t_progress_ref, reason="folded")
            return
        # #890: a later wake failing on the same latched usage limit edits
        # a counter into the first such error instead of pushing its own.
        capped_head = (
            _capped_wake_error_head(turn, completed)
            if turn is not None
            and run_ok is False
            and _cost_alert_obj is None
            and not _outlier_text
            and safeguard is None
            # #896: the error that ends the session keeps its own final, so
            # its stop line is seen (a counter edit would drop it).
            and not acct.budget_stop_text
            and _consolidating()
            else None
        )
        if (
            turn is not None
            and capped_head is not None
            and await _coalesce_capped_wake_error(turn, capped_head)
        ):
            delivery["sent"] = True
            if t_edits is not None:
                await t_edits.stop_repaints()
            if t_progress_ref is not None:
                with contextlib.suppress(Exception), message_kind("progress"):
                    await cfg.transport.delete(ref=t_progress_ref)
                _release_progress(t_progress_ref, reason="capped_repeat")
            return
        if turn is not None:
            _promote_quiet_breakout(turn)
            t_notify = turn.notify  # a quiet batch's breakout always pushes

        # #981: an engine's decision card (Antigravity Plan first) goes out
        # as the final's last message — after every footer above.
        final_rendered = _append_review_card(
            final_rendered, completed.usage, cfg.transport
        )

        can_edit_final = t_progress_ref is not None
        edit_ref = None if t_notify or not can_edit_final else t_progress_ref

        # #591: stop progress repaints BEFORE the send so a queued render
        # can't overwrite the final message. (The early path already set
        # this via note_final; this covers the post-return path.)
        if t_edits is not None:
            await t_edits.stop_repaints()

        # #928: committed once handed to the transport. The outbox delivers a
        # queued send even if this await is cut short (the early path's
        # bounded scope), so a timeout after the send landed — e.g. stalled on
        # the replace-delete — must not let the post-return path send it
        # again. Only a raised send (nothing queued) stays undelivered. A
        # multi-chunk final cut short part-way queues its remaining chunks
        # in the transport, so it is neither duplicated nor left partial.
        delivery["sent"] = True
        if running_task is not None:
            running_task.final_sent = True
        try:
            final_ref = await send_result_message(
                cfg,
                channel_id=incoming.channel_id,
                reply_to=t_reply_to,
                progress_ref=t_progress_ref,
                message=final_rendered,
                notify=t_notify,
                edit_ref=edit_ref,
                replace_ref=t_progress_ref,
                delete_tag="final",
                thread_id=incoming.thread_id,
            )
        except Exception:
            delivery["sent"] = False
            raise
        final_unconfirmed = final_ref is None and _pop_unconfirmed_send(
            cfg.transport, incoming.channel_id
        )
        if final_ref is not None:
            if not getattr(cfg.transport, "private", False):  # a captured run
                config_hold.final_out()
        elif t_progress_ref is not None:
            # #1166: the final may or may not be in the chat, and the
            # replace-delete only runs on a confirmed send — so without this
            # the card keeps "working" and a live cancel button for good.
            await finalise_progress_after_lost_final(
                cfg,
                channel_id=incoming.channel_id,
                progress_ref=t_progress_ref,
                presenter=effective_presenter,
                state=state,
                elapsed_s=elapsed_final,
                status=status,
                unconfirmed=final_unconfirmed,
            )
        await _retire_review_cards(cfg.transport, completed.usage)
        await _queue_auto_approved(cfg.transport, completed.usage, reply_to=t_reply_to)
        if (
            capped_head is not None
            and final_ref is not None
            and not final_rendered.extra.get("followups")
        ):
            # #890: the first error of this limit — later repeats edit it.
            capped_wake_error.clear()
            capped_wake_error.update(
                head=capped_head, ref=final_ref, rendered=final_rendered, repeats=0
            )
        if (
            turn is not None
            and turn.notify
            and turn.reason in FOLDABLE_REASONS
            and (final_ref is not None or final_unconfirmed)
        ):
            # #785 part 2 / #1950: this batch of background work has pushed
            # (or may have pushed on an unconfirmed send); a definitive send
            # failure must not record pushed task/turn state or consume a
            # panel breakout.
            turn_task_ids, turn_task_generations = _turn_task_descriptors(turn.detail)
            bg_status.note_breakout(
                task_ids=turn_task_ids,
                task_generations=turn_task_generations,
                turn=turn.turn,
                already_announced=bool((turn.detail or {}).get("already_announced")),
                reason=turn.reason,
            )

        # Unregister progress persistence after the final message is sent.
        # Must happen AFTER send_result_message() so a crash between
        # delete_ephemeral() and here still has an orphan cleanup pointer.
        _release_progress(t_progress_ref, reason="final")

    # ── #776 live-session follow-up turns ─────────────────────────────────

    def _is_live_run() -> bool:
        engine_state = getattr(edits.stream, "engine_state", None)
        return bool(getattr(engine_state, "live_mode", False))

    def _outbox_cutoffs(oc: Any, run_root: Path) -> tuple[float | None, float | None]:
        """#924: (send_after, archive_before) for this delivery. Send uses
        this dispatch's own start; archive uses the oldest active run on the
        same project root, so one chat finishing can't quarantine a file a
        concurrent, earlier-started run (same project) is about to deliver.
        ``send`` policy = no age classification (legacy kill switch)."""
        if getattr(oc, "outbox_stale_policy", "archive") == "send":
            return None, None
        from .telegram.outbox_delivery import (
            _OUTBOX_FRESH_GRACE_S,
            oldest_active_since,
        )

        send_after = run_outbox_since - _OUTBOX_FRESH_GRACE_S
        archive_before = (
            min(oldest_active_since(run_root, run_outbox_since), run_outbox_since)
            - _OUTBOX_FRESH_GRACE_S
        )
        return send_after, archive_before

    async def _quiet_end(
        t_edits: ProgressEdits | None, t_progress_ref: MessageRef | None
    ) -> bool:
        """#1220: delete the run's progress message and its trigger label
        instead of sending a final. False (send the final as usual) when the
        progress message couldn't be deleted."""
        if t_edits is not None:
            await t_edits.stop_repaints()
        if t_progress_ref is not None:
            try:
                with message_kind("progress"):
                    deleted = await cfg.transport.delete(ref=t_progress_ref)
            except Exception:  # noqa: BLE001 — fall back to a normal final
                deleted = False
            if not deleted:
                logger.warning(
                    "trigger.quiet_end.delete_failed",
                    trigger=context.trigger_source if context else None,
                )
                return False
        with contextlib.suppress(Exception):
            await cfg.transport.delete(ref=user_ref)  # the trigger's label
        logger.info(
            "trigger.quiet_end",
            trigger=context.trigger_source if context else None,
            run_id=context.run_id if context else None,
        )
        return True

    async def _deliver_outbox_now(reply_to_msg_id: MessageId) -> None:
        """Deliver ``.untether-outbox/`` right after a live turn's final —
        a live run's generator only returns when the session closes, which
        would hold turn files back until then. #924: the cutoff is the
        session's (dispatch's) start, not the turn's — a background task
        started in turn 2 can write before the wake turn that reports it."""
        oc = _load_outbox_settings(cfg)
        if cfg.send_file is None or oc is None:
            return
        from .telegram.outbox_delivery import deliver_outbox_files
        from .utils.paths import get_run_base_dir

        run_root = get_run_base_dir()
        if run_root is None:
            return
        send_after, archive_before = _outbox_cutoffs(oc, run_root)
        try:
            result = await deliver_outbox_files(
                send_file=cfg.send_file,
                channel_id=incoming.channel_id,
                thread_id=incoming.thread_id,
                reply_to_msg_id=reply_to_msg_id,
                run_root=run_root,
                outbox_dir=_run_outbox_dir(oc),
                deny_globs=oc.deny_globs,
                max_download_bytes=oc.max_download_bytes,
                max_files=oc.outbox_max_files,
                cleanup=oc.outbox_cleanup,
                deliver_directories=getattr(oc, "outbox_deliver_directories", "off"),
                send_after=send_after,
                archive_before=archive_before,
                seen=outbox_seen,
                sent_keys=outbox_sent,
                keep_folder=True,
            )
        except Exception:  # noqa: BLE001
            logger.warning("outbox.delivery_failed", exc_info=True)
            return
        await _surface_outbox_skipped(
            cfg,
            incoming,
            user_ref,
            result.skipped,
            oc,
            result=_untold(result),
            outside=_outside_and_prune(oc, run_root),
        )

    # #829: whether this run's closing notice named tasks — only then does
    # the "closed" outcome get its own line.
    closing_named_tasks: dict[str, str] = {}
    # #887: the listener is subscribed as soon as the session is known, so a
    # session closed at its time limit during the FIRST turn is announced
    # too. Until the first result opens the gate (``all``) it only passes
    # ``abs_cap`` notices — every other notice keeps its post-result start.
    live_notices: dict[str, bool] = {"subscribed": False, "all": False}

    def _subscribe_live_notices(sid: ResumeToken | None) -> None:
        if live_notices["subscribed"] or sid is None:
            return
        live = live_backend(runner.engine)
        if live is None:
            return
        live_notices["subscribed"] = live.add_listener(sid.value, _on_live_notice)

    async def _on_live_died(payload: dict[str, Any]) -> None:
        """#1001: the idle live session's process died without a close by
        Untether. Re-finalise the status message (its rows were ended by the
        dying CLI and may read ❌ failed) and say so in the chat, replying to
        the message that launched the background work."""
        tasks = [t for t in payload.get("tasks", []) if isinstance(t, str)]
        task_ids = [t for t in payload.get("task_ids", []) if isinstance(t, str)]
        try:
            await bg_status.session_died(task_ids)
        except Exception:  # noqa: BLE001 — the status message is best-effort
            logger.warning("background_status.died_failed", exc_info=True)
        target = bg_status.fold_target
        reply_to = (
            target.reply_to
            if target is not None
            and target.reply_to is not None
            and any(tid in target.tasks for tid in task_ids)
            else turn_router.last_reply_to
        )
        raw_rc = payload.get("rc")
        text = _live_died_notice(
            rc=raw_rc
            if isinstance(raw_rc, int) and not isinstance(raw_rc, bool)
            else None,
            signal_name=(
                payload.get("signal_name")
                if isinstance(payload.get("signal_name"), str)
                else None
            ),
            tasks=tasks,
            quarantined=payload.get("quarantined") is True,
            # #964: Codex app-server sessions die too.
            name=getattr(live_backend(runner.engine), "display_name", "Claude"),
        )
        try:
            await cfg.transport.send(
                channel_id=incoming.channel_id,
                message=RenderedMessage(text=text),
                options=SendOptions(
                    reply_to=reply_to,
                    notify=True,
                    thread_id=incoming.thread_id,
                ),
            )
        except Exception:  # noqa: BLE001
            logger.warning("live_session.notice_failed", exc_info=True)

    async def _await_final_handed_off() -> None:
        """#1072: a session closed at its time limit right after a turn
        ended announces it only after that turn's final is handed to the
        transport — the close follows the result within a poll, while the
        final is still being rendered. Bounded; a final that never comes
        (held for a recovery) just lets the notice through."""
        # Polled: the hand-off is two flags set on different paths (the
        # first turn's early final, a follow-up turn's router delivery).
        for _ in range(int(_CLOSING_NOTICE_FINAL_WAIT_S / _CLOSING_NOTICE_POLL_S)):
            if final_delivery["sent"] and turn_router.current is None:
                return
            await anyio.sleep(_CLOSING_NOTICE_POLL_S)
        logger.info(
            "live_session.notice_final_wait_expired",
            wait_s=_CLOSING_NOTICE_FINAL_WAIT_S,
        )

    # #1877: sent one after the other by a task of their own. The process can be
    # gone before "Stopping…" is out, and its teardown doesn't wait for long.
    live_notice_queue: list[tuple[str, dict[str, Any]]] = []
    live_notice_sender = {"busy": False}

    async def _on_live_notice(kind: str, payload: dict[str, Any]) -> None:
        if kind == "read":  # #1911: a steer Codex read while being cancelled
            pop_followup_anchor(payload.get("command_uuid"))
            return
        if payload.get("reason") == "budget_stop" and not budget_stop["told"]:
            budget_stop["held"].append((kind, payload))
            return
        await _queue_live_notice(kind, payload)

    async def _queue_live_notice(kind: str, payload: dict[str, Any]) -> None:
        live_notice_queue.append((kind, payload))
        if live_notice_sender["busy"]:
            return
        live_notice_sender["busy"] = True
        if (tg := turn_task_group["tg"]) is not None:
            tg.start_soon(_send_live_notices)  # the run ends after it
        else:
            await _send_live_notices()

    async def _send_live_notices() -> None:
        try:
            # Shielded and bounded, as ``_delete_turn_ephemeral``.
            with anyio.move_on_after(60, shield=True):
                while live_notice_queue:
                    await _send_live_notice(*live_notice_queue.pop(0))
        finally:
            live_notice_sender["busy"] = False

    async def _say_goal(text: str) -> None:
        with contextlib.suppress(Exception):
            await cfg.transport.send(
                channel_id=incoming.channel_id,
                message=RenderedMessage(text=text),
                options=SendOptions(
                    reply_to=turn_router.last_reply_to,
                    notify=False,
                    thread_id=incoming.thread_id,
                ),
            )

    def _goal_to_settle() -> bool | None:
        """#1980: True: paused, to be said. False: to be paused now that the
        process is gone. None: no goal."""
        # Codex's last word counts, it may have come during the interrupt.
        status = getattr(
            getattr(edits.stream, "engine_state", None), "goal_status", None
        )
        if status == "active":
            return False
        if status == "paused" and outcome.goal_paused is False:
            return True
        return outcome.goal_paused

    async def _settle_stopped_goal() -> None:
        """#1980: a stopped goal stays stopped. After the card, which doesn't wait
        for it; the chat's next message does (``session_free``)."""
        paused = _goal_to_settle()
        try:
            # A resumed run may have been stopped before Codex named its session.
            resume = _session_token(outcome.resume or resume_token)
            if paused is False and resume is not None:
                engine_state = getattr(edits.stream, "engine_state", None)
                paused = await _engine_hook(runner, "pause_goal")(
                    resume.value,
                    gone=True,
                    known=getattr(engine_state, "goal_status", None) == "active",
                )
            elif paused is False:
                paused = None
        finally:
            if running_task is not None:
                running_task.session_free.set()
        if paused is None or (running_task and running_task.reset.is_set()):
            return  # after /new nobody goes on with it
        from .runners.codex_reads import goal_notice

        await _say_goal(goal_notice(paused))

    async def _send_live_notice(kind: str, payload: dict[str, Any]) -> None:
        if kind == "goal":  # #1981
            await _say_goal(payload["text"])
            return
        if kind == "not_run":
            # Per turn, the first one included (no #887 gate: it isn't a
            # session notice).
            # Off the reader's task: a busy outbox holds a send for seconds.
            if (tg := turn_task_group["tg"]) is not None:
                tg.start_soon(_on_steers_not_run, payload)
            else:
                await _on_steers_not_run(payload)
            return
        # /new says itself what it stopped.
        answers_cancel = (
            payload.get("reason") == "cancel"
            and running_task is not None
            and running_task.cancel_reply_due
            and not running_task.reset.is_set()
        )
        if not live_notices["all"] and payload.get("reason") != "abs_cap":
            if running_task is None or not answers_cancel:
                return  # #887: before the first result only the time limit speaks
            # #1877: after the answer that is on its way. If none goes out, the
            # run's card says "cancelled" instead.
            while not final_delivery["sent"]:
                if running_task.done.is_set():
                    return
                await anyio.sleep(_CLOSING_NOTICE_POLL_S)
        if kind == "died":
            await _on_live_died(payload)
            return
        if kind == "closed":
            reason = closing_named_tasks.pop("reason", None)
            if reason is None:
                return
            if running_task is not None and running_task.reset.is_set():
                reason = "new"
            quarantined = payload.get("quarantined") is True
            if reason == "options_changed" and not quarantined:
                return  # the queued message already resumes the session
            try:
                await cfg.transport.send(
                    channel_id=incoming.channel_id,
                    message=RenderedMessage(
                        text=_live_closed_notice(quarantined, reason)
                    ),
                    options=SendOptions(
                        reply_to=turn_router.last_reply_to,
                        notify=False,
                        thread_id=incoming.thread_id,
                    ),
                )
            except Exception:  # noqa: BLE001
                logger.warning("live_session.notice_failed", exc_info=True)
            return
        if kind != "closing":
            return
        tasks = [t for t in payload.get("tasks", []) if isinstance(t, str)]
        hooks = [h for h in payload.get("hooks", []) if isinstance(h, str)]
        codex_jobs = [j for j in payload.get("codex_jobs", []) if isinstance(j, str)]
        raw_count = payload.get("hook_count")
        hook_count = (
            raw_count
            if isinstance(raw_count, int) and not isinstance(raw_count, bool)
            else None
        )
        if hooks and hook_count is not None and hook_count <= 0:
            hooks = []  # #812: nothing was still running
        # #887: a turn cut short at the session time limit is always
        # announced — there may be no background task to name.
        cap_mid_turn = (
            payload.get("reason") == "abs_cap" and payload.get("mid_turn") is True
        )
        if not tasks and not hooks and not codex_jobs and not cap_mid_turn:
            if answers_cancel:  # its work ended just now: only "Stopped"
                closing_named_tasks["reason"] = "cancel"
            if payload.get("reason") == "wake_cap":
                # #925 §14.4: say why the self-paced loop stopped.
                try:
                    await cfg.transport.send(
                        channel_id=incoming.channel_id,
                        message=RenderedMessage(
                            text=_wake_cap_notice(payload.get("wake_cap"))
                        ),
                        options=SendOptions(
                            reply_to=turn_router.last_reply_to,
                            notify=True,
                            thread_id=incoming.thread_id,
                        ),
                    )
                except Exception:  # noqa: BLE001
                    logger.warning("live_session.notice_failed", exc_info=True)
            return
        raw_hold = payload.get("max_hold_s")
        raw_max = payload.get("max_s")
        text = _live_closing_notice(
            str(payload.get("reason")),
            tasks,
            hooks,
            hook_count,
            max_hold_s=(
                float(raw_hold)
                if isinstance(raw_hold, int | float) and not isinstance(raw_hold, bool)
                else None
            ),
            rearm_on_progress=payload.get("rearm_on_progress") is not False,
            mid_turn=cap_mid_turn,
            max_s=(
                float(raw_max)
                if isinstance(raw_max, int | float) and not isinstance(raw_max, bool)
                else None
            ),
            codex_jobs=codex_jobs,
        )
        if tasks or codex_jobs or cap_mid_turn:
            closing_named_tasks["reason"] = str(payload.get("reason"))
        if payload.get("reason") == "abs_cap" and not cap_mid_turn:
            await _await_final_handed_off()
        try:
            await cfg.transport.send(
                channel_id=incoming.channel_id,
                message=RenderedMessage(text=text),
                options=SendOptions(
                    reply_to=turn_router.last_reply_to,
                    notify=True,
                    thread_id=incoming.thread_id,
                ),
            )
        except Exception:  # noqa: BLE001
            logger.warning("live_session.notice_failed", exc_info=True)

    # ── Post-return recovery gates (#900: shared with the early path) ─────
    # Each answers "would this recovery act on the run's result?" from the
    # same inputs whether asked post-return or the moment an errored result
    # arrives in a live session — so the two paths cannot drift.
    def _empty_resend_due() -> bool:
        """#596/#631: the empty-resume auto-resend (armed by _deliver_final
        for an ok 0-turn result only)."""
        return empty_resume["pending"] and _empty_resent_count < 1

    def _auto_continue_due(
        completed: CompletedEvent, run_outcome: RunOutcome, ac: Any
    ) -> bool:
        stream = edits.stream
        resume = completed.resume or run_outcome.resume
        return bool(ac.enabled) and _should_auto_continue(
            last_event_type=stream.last_event_type if stream else None,
            engine=runner.engine,
            cancelled=run_outcome.cancelled,
            resume_value=resume.value if resume else None,
            auto_continued_count=_auto_continued_count,
            max_retries=ac.max_retries,
            proc_returncode=stream.proc_returncode if stream else None,
            saw_result=bool(getattr(stream, "saw_result", False)),
        )

    def _stream_idle_retry_due(
        completed: CompletedEvent, run_outcome: RunOutcome, watchdog: Any
    ) -> bool:
        stream = edits.stream
        resume = completed.resume or run_outcome.resume
        return _should_stream_idle_retry(
            watchdog=watchdog,
            # #905: the run's own class, not the engine state's latest.
            stream_idle_class=run_outcome.stream_idle_class,
            run_ok=completed.ok,
            cancelled=run_outcome.cancelled,
            resume_present=resume is not None,
            retried_count=_stream_idle_retried_count,
            proc_returncode=stream.proc_returncode if stream else None,
            usage=completed.usage,
            engine=completed.engine,
            session_id=resume.value if resume is not None else None,
        )

    def _deliver_error_early(
        completed: CompletedEvent, run_outcome: RunOutcome
    ) -> bool:
        """#900: deliver an errored first result now instead of post-return.

        A live session's run generator only returns when the session closes
        — after any background work it is holding for — while each wake
        final is delivered as it arrives, so a held error final was
        overtaken (mac 2026-10-02: a wake error 14 s before the run's own).
        Only a real CLI ``result`` in a live session qualifies, and only
        when no post-return recovery (empty-resume resend, auto-continue,
        #572 retry) would act on it; cancels and interrupted turns keep the
        post-return render. Anything else keeps today's path.
        """
        if completed.ok is not False or not _is_live_run():
            return False
        stream = edits.stream
        # A synthesized stream-end error arrives as the stream ends — there
        # is no hold to cut short.
        if not getattr(stream, "saw_result", False):
            return False
        from .schemas.claude import CLAUDE_ABORTED_TERMINAL_REASONS

        if (completed.usage or {}).get(
            "terminal_reason"
        ) in CLAUDE_ABORTED_TERMINAL_REASONS:
            return False
        if run_outcome.cancelled or (
            running_task is not None and running_task.cancel_requested.is_set()
        ):
            return False
        sid = completed.resume or run_outcome.resume
        if (
            _empty_resend_due()
            or _auto_continue_due(
                completed, run_outcome, _load_auto_continue_settings()
            )
            or _stream_idle_retry_due(completed, run_outcome, _load_watchdog_settings())
        ):
            logger.info(
                "final.error_held_for_recovery",
                session_id=sid.value if sid else None,
            )
            return False
        logger.info(
            "final.error_delivered_early", session_id=sid.value if sid else None
        )
        return True

    async def _on_run_completed(
        completed: CompletedEvent, run_outcome: RunOutcome
    ) -> None:
        await _deliver_final(completed, run_outcome)

    async def _after_run_delivered(
        completed: CompletedEvent, run_outcome: RunOutcome
    ) -> None:
        """What follows the run's early final. #991: its own callback, so a
        send that outlives the early-delivery bound can't cancel these too."""
        if completed.ok is False:
            # #900: an early error final. A failed run sends no outbox files
            # (the post-return path still surfaces skipped ones), and its
            # live session is already closing — no listener, no status.
            return
        if not _is_live_run():
            await _budget_stop_close()  # #896
            return
        # #1794: the session may stay open for hours; off the event pull (#1468).
        tg = turn_task_group["tg"]
        if tg is not None:
            tg.start_soon(_delete_first_turn_notes)
        # #991: the listener first — it never waits on Telegram, so a slow
        # file send below can't keep the session's notices gated.
        sid = completed.resume or run_outcome.resume
        live_notices["all"] = True
        _subscribe_live_notices(sid)
        await _deliver_outbox_now(user_ref.message_id)
        # #777: background work outlives the answer — open its status message.
        await _bg_after_turn()
        await _budget_stop_close()  # #896

    def _new_turn_tracker() -> ProgressTracker:
        tracker = ProgressTracker(engine=runner.engine, clock=clock)
        if progress_tracker.meta:
            tracker.meta = {
                k: v for k, v in progress_tracker.meta.items() if k != "complete"
            }
        tracker.resume = progress_tracker.resume
        return tracker

    def _register_turn_card(ctx: _TurnCtx) -> None:
        """Replies, /cancel and the cancel button on this turn's message reach
        the live run. A follow-up's "⏳ queued" card counts from the turn's
        start: the scheduler has let go of it, and its first edit can wait on
        Telegram's pacing. ``_close_turn_progress`` takes it out again."""
        _note_held_mode(ctx.tracker, incoming.channel_id, ctx.reply_to.message_id)
        if (
            ctx.progress_ref is not None
            and running_task is not None
            and running_tasks is not None
            and not ctx.delivery.get("ended")
        ):
            running_tasks[ctx.progress_ref] = running_task
            running_task.cancelled_followups.pop(ctx.progress_ref, None)

    def _unregister_turn_card(ctx: _TurnCtx) -> None:
        """#1867: a cancel on it would stop the turn after this one."""
        if ctx.progress_ref is not None and running_tasks is not None:
            running_tasks.pop(ctx.progress_ref, None)

    async def _create_turn_progress(ctx: _TurnCtx) -> None:
        st = await send_initial_progress(
            cfg,
            channel_id=incoming.channel_id,
            reply_to=ctx.reply_to,
            label="working",
            tracker=ctx.tracker,
            progress_ref=ctx.progress_ref,
            resume_formatter=runner.format_resume,
            context_line=context_line,
            thread_id=incoming.thread_id,
            trigger=unattended_trigger(context),  # #1515
            followup_progress=True,
            presenter=effective_presenter,  # it can show rows already (#1871)
        )
        if st.ref is None:
            ctx.progress_gave_up |= st.unconfirmed  # #1029
            return
        turn_edits = ProgressEdits(
            transport=cfg.transport,
            presenter=effective_presenter,
            channel_id=incoming.channel_id,
            progress_ref=st.ref,
            tracker=ctx.tracker,
            started_at=ctx.started_at,
            clock=clock,
            last_rendered=st.last_rendered,
            resume_formatter=runner.format_resume,
            context_line=context_line,
            thread_id=incoming.thread_id,
            min_render_interval=progress_cfg.min_render_interval,
        )
        _configure_edits(turn_edits)
        turn_edits._heartbeat_interval = progress_cfg.heartbeat_interval
        turn_edits.stream = edits.stream
        turn_edits.pid = edits.pid
        # #929: read-only — the turn ignores surfaced requests and never
        # offers (``run_level`` is False); only the run-level edits retire.
        turn_edits.orphan_approvals = edits.orphan_approvals
        if running_task is not None:
            turn_edits.cancel_event = running_task.cancel_requested
        ctx.edits = turn_edits
        _unregister_turn_card(ctx)  # the edit may have moved to a new message
        ctx.progress_ref = st.ref
        _register_turn_card(ctx)
        scope = anyio.CancelScope()
        ctx.edits_scope = scope

        async def _run_turn_edits() -> None:
            try:
                with scope:
                    await turn_edits.run()
            except cancel_exc_type:
                return

        if turn_task_group["tg"] is not None:
            turn_task_group["tg"].start_soon(_run_turn_edits)

    async def _close_turn_progress(ctx: _TurnCtx) -> None:
        if ctx.edits is not None:
            # #1468: off the event pull. Each delete waits out the chat's
            # pacing (lowest priority), which held a live engine's reader
            # ~12 s after a Deny and delayed a queued follow-up.
            tg = turn_task_group["tg"]
            if tg is not None:
                tg.start_soon(_delete_turn_ephemeral, ctx.edits)
            else:
                await ctx.edits.delete_ephemeral()
        if ctx.edits_scope is not None:
            ctx.edits_scope.cancel()
        _unregister_turn_card(ctx)

    async def _delete_turn_ephemeral(turn_edits: ProgressEdits) -> None:
        # Shielded and bounded (as the run-end ``turn_router.aclose``), so a
        # /cancel can't leave the turn's approval push or feedback behind.
        with anyio.move_on_after(60, shield=True):
            await turn_edits.delete_ephemeral()

    async def _delete_first_turn_notes() -> None:
        if edits.progress_ref is not None:
            with anyio.move_on_after(60, shield=True):
                await edits.delete_notes(edits.progress_ref.message_id)

    async def _discard_turn_progress(ctx: _TurnCtx) -> None:
        """#1015: delete a turn's progress message that no final will
        replace (the CLI closed the turn as ``no_query``).

        A follow-up's progress message is its "⏳ queued" placeholder, edited
        in place — that one is the user's anchor and is never deleted.
        """
        if ctx.edits is None or ctx.progress_ref is None:
            return
        if ctx.reason == "followup":
            return
        # Stop repaints first so a queued render can't land after the delete.
        await ctx.edits.stop_repaints()
        with contextlib.suppress(Exception), message_kind("progress"):
            await cfg.transport.delete(ref=ctx.progress_ref)
        _release_progress(ctx.progress_ref, reason="no_query")

    async def _deliver_turn_cancelled(ctx: _TurnCtx) -> None:
        """#806: a follow-up / wake turn the user cancelled renders exactly
        like a cancelled first turn (``cancelled · claude · Ns``), not as an
        error. One send — it runs under the run-end shielded timeout."""
        if ctx.delivery["sent"]:
            return
        ctx.delivery["cancel_tried"] = True
        # #890: a cancelled turn ends a run of capped repeats too.
        capped_wake_error.clear()
        state = _close_cancelled_actions(
            _card_snapshot(
                ctx.tracker,
                resume_formatter=runner.format_resume,
                context_line=context_line,
            ),
            channel_id=incoming.channel_id,
        )
        if not ctx.delivery.get("ended"):
            _record_export_cancelled(
                state.resume,
                reason=(running_task and running_task.stop_reason) or "cancelled",
                channel_id=incoming.channel_id,
            )
        rendered = effective_presenter.render_progress(
            state,
            elapsed_s=clock() - ctx.started_at,
            label="`cancelled`",
        )
        if ctx.edits is not None:
            # Stop progress repaints so a queued render can't overwrite it.
            await ctx.edits.stop_repaints()
        await send_result_message(
            cfg,
            channel_id=incoming.channel_id,
            reply_to=ctx.reply_to,
            progress_ref=ctx.progress_ref,
            message=rendered,
            notify=False,
            edit_ref=ctx.progress_ref,
            replace_ref=ctx.progress_ref,
            delete_tag="cancel",
            thread_id=incoming.thread_id,
        )
        ctx.delivery["sent"] = True
        _release_progress(ctx.progress_ref, reason="cancelled")

    async def _deliver_turn(completed: CompletedEvent, ctx: _TurnCtx) -> None:
        from .schemas.claude import CLAUDE_ABORTED_TERMINAL_REASONS

        terminal_reason = (completed.usage or {}).get("terminal_reason")
        # #1443: other engines (Codex, Antigravity) end a cancelled turn as
        # an error — the same /cancel gate the first turn uses. Once a
        # ``cancelled`` render has failed, ``aclose``'s fallback final stays.
        user_cancelled = (
            not completed.ok
            and not ctx.delivery.get("cancel_tried")
            and running_task is not None
            and running_task.cancel_requested.is_set()
        )
        if terminal_reason in CLAUDE_ABORTED_TERMINAL_REASONS or user_cancelled:
            # #806: the CLI reported the turn as interrupted.
            logger.info(
                "live_turn.cancelled",
                turn=ctx.turn,
                reason=terminal_reason,
                turn_reason=ctx.reason,
            )
            if not ctx.delivery["sent"]:
                # It still spent money: account it before rendering
                # ``cancelled`` (budget/outlier notices are not rendered).
                _account_completion(
                    completed,
                    completed.resume,
                    turn=ctx,
                    elapsed_s=clock() - ctx.started_at,
                    answer_len=len(completed.answer or ""),
                )
                await _budget_stop_close(delivered=False)
            await _deliver_turn_cancelled(ctx)
            await _deliver_outbox_now(ctx.reply_to.message_id)
            await _bg_after_turn()
            await _budget_stop_close()  # #896
            return
        await _deliver_final(completed, RunOutcome(resume=completed.resume), turn=ctx)
        await _deliver_outbox_now(ctx.reply_to.message_id)
        # #777: a later turn may have launched (more) background work.
        await _bg_after_turn()
        await _budget_stop_close()  # #896

    async def _close_cut_followup(
        reply_to: MessageRef, card: MessageRef | None
    ) -> None:
        """A follow-up cancelled before its turn was opened here."""
        try:
            await _deliver_turn_cancelled(
                _TurnCtx(
                    turn=0,
                    reason="followup",
                    tracker=_new_turn_tracker(),
                    reply_to=reply_to,
                    started_at=clock(),
                    notify=False,
                    header=None,
                    progress_ref=card,
                )
            )
        except Exception:  # noqa: BLE001
            logger.debug("live_followup.cancel_failed", exc_info=True)

    async def _resolve_unrun_followups() -> None:
        """Follow-ups written into the live session whose turn never started
        (the session ended first) must not sit on "⏳ queued" forever."""
        if running_task is not None:
            # First, also one whose write has failed and has no anchor any more.
            for card, reply_to in [*running_task.cancelled_followups.items()]:
                for uuid, entry in [*_FOLLOWUP_ANCHORS.items()]:
                    if entry[2] == card:
                        del _FOLLOWUP_ANCHORS[uuid]
                await _close_cut_followup(reply_to, card)
        engine_state = getattr(edits.stream, "engine_state", None)
        for uuid in getattr(engine_state, "cut_followups", ()):
            # #1923: Claude had begun on it, so it's cancelled, not "never ran".
            if (anchor := pop_followup_anchor(uuid)) is not None:
                await _close_cut_followup(*anchor)
        sid = progress_tracker.resume or getattr(
            getattr(edits, "stream", None), "found_session", None
        )
        if sid is None:
            return
        # #921: a follow-up whose write is still in flight is its writer's
        # to resolve — wait (bounded) for its verdict before draining.
        await _await_in_flight_followups(sid.value)
        text = (
            "\N{WARNING SIGN} The session ended before this message ran "
            "— please send it again."
        )
        reset = running_task is not None and running_task.reset.is_set()
        if reset:  # #1732: /new dropped it, like a message still queued
            from .telegram.first_start import dropped_notice

            text = dropped_notice(1, command="new")
        for reply_to, placeholder in drain_followup_anchors(sid.value):
            await _send_unrun_notice(
                sid.value, reply_to, placeholder, text, expected=reset
            )

    async def _send_unrun_notice(
        session_id: str,
        reply_to: MessageRef,
        placeholder: MessageRef | None,
        text: str,
        *,
        expected: bool = False,
    ) -> None:
        try:
            # #823: name the surface on a failed edit/send's error line.
            with message_kind("followup_notice"):
                if placeholder is not None:
                    await cfg.transport.edit(
                        ref=placeholder, message=RenderedMessage(text=text)
                    )
                else:
                    await cfg.transport.send(
                        channel_id=reply_to.channel_id,
                        message=RenderedMessage(text=text),
                        options=SendOptions(
                            reply_to=reply_to, thread_id=reply_to.thread_id
                        ),
                    )
        except Exception:  # noqa: BLE001
            logger.debug("live_followup.unrun_notice_failed", exc_info=True)
        # #1083: an Antigravity steer that never ran logs under its own
        # engine's name; Claude's event name is unchanged.
        (logger.info if expected else logger.warning)(
            "claude.live_session.followup_not_run"
            if runner.engine == "claude"
            else f"{runner.engine}.steer.not_run",
            session_id=session_id,
            user_msg_id=reply_to.message_id,
        )

    async def _on_steers_not_run(payload: dict[str, Any]) -> None:
        """#977: a warm Antigravity turn ended with steers its gate never
        delivered; #1876: a Codex turn stopped with steers it hadn't read.
        They won't run in a later turn, so say so now rather than when the
        whole process ends."""
        sid = progress_tracker.resume
        answers = payload.get("answers", ())
        for command_uuid in payload.get("command_uuids", []):
            anchor = pop_followup_anchor(command_uuid)
            if anchor is None or sid is None:
                continue
            reply_to, placeholder = anchor
            await _send_unrun_notice(
                sid.value,
                reply_to,
                placeholder,
                "\N{WARNING SIGN} Antigravity finished its turn before this "
                "message reached it — please send it again."
                if runner.engine == "antigravity"
                else "\N{WARNING SIGN} Codex stopped before it read "
                + ("your answer" if command_uuid in answers else "this message")
                + " — please send it again.",
            )

    def _refresh_presenter() -> None:
        """#1871: each turn takes the chat's ``/verbose`` as it is by then."""
        nonlocal effective_presenter
        _refresh_progress_settings(cfg.presenter, effective_presenter)
        effective_presenter = _resolve_presenter(cfg.presenter, incoming.channel_id)

    turn_task_group: dict[str, Any] = {"tg": None}
    turn_router = FollowupTurnRouter(
        new_tracker=_new_turn_tracker,
        create_progress=_create_turn_progress,
        close_progress=_close_turn_progress,
        on_turn_opened=_register_turn_card,
        on_turn_ended=_unregister_turn_card,
        discard_progress=_discard_turn_progress,
        deliver=_deliver_turn,
        default_reply_to=user_ref,
        followup_notify=cfg.final_notify,
        clock=clock,
        # #785 part 2: a thinking note alone doesn't open a progress message
        # for a wake turn that may fold into the status message — nor does a
        # read-only result-collection call (#813).
        progress_for=lambda evt: (
            not _consolidating()
            or (evt.action.kind != "note" and not is_collection_action(evt.action))
        ),
        deliver_cancelled=_deliver_turn_cancelled,
        on_turn_started=_refresh_presenter,
    )

    edits.control_surface_probe = build_control_surface_probe(edits, turn_router)

    # #929: standalone approval messages for requests with no visible host.
    def _orphan_task(agent_id: str | None) -> Any:
        if not agent_id:
            return None
        tasks = getattr(getattr(edits.stream, "engine_state", None), "tasks", None)
        return tasks.get(agent_id) if isinstance(tasks, dict) else None

    def _orphan_label(agent_id: str | None) -> str | None:
        task = _orphan_task(agent_id)
        return task_label(task) if task is not None else None

    def _orphan_anchor(agent_id: str | None) -> MessageRef | None:
        # #795 pattern: reply to the prompt whose turn launched the agent;
        # else the message the live session's latest turn answered (never
        # turn 1's progress ref — the final may have replaced it).
        task = _orphan_task(agent_id)
        origin = getattr(task, "origin_turn", None) if task is not None else None
        if isinstance(origin, int) and not isinstance(origin, bool):
            return turn_router.anchor_for_turn(origin)
        return turn_router.last_reply_to

    edits.orphan_approvals = OrphanApprovalSurface(
        transport=cfg.transport,
        channel_id=incoming.channel_id,
        thread_id=incoming.thread_id,
        clock=clock,
        label_for=_orphan_label,
        anchor_for=_orphan_anchor,
        first_s=edits._STALL_THRESHOLD_APPROVAL_FIRST,
        repeat_s=edits._STALL_THRESHOLD_APPROVAL,
    )

    def _bg_session_idle() -> bool:
        # The live session sits between turns: no wake / follow-up turn is
        # running that could still break out and push (#785).
        engine_state = getattr(edits.stream, "engine_state", None)
        return (
            bool(getattr(engine_state, "completed_turns", 0))
            and not getattr(engine_state, "turn_open", True)
            and not turn_router.active
        )

    def _bg_status_anchor(live: list[Any]) -> MessageRef:
        # #795: reply to the prompt that launched the (most recent) tasks.
        latest = max(live, key=lambda t: getattr(t, "started_at", 0.0) or 0.0)
        origin = getattr(latest, "origin_turn", None)
        return turn_router.anchor_for_turn(origin if isinstance(origin, int) else None)

    bg_status = BackgroundStatusManager(
        transport=cfg.transport,
        channel_id=incoming.channel_id,
        thread_id=incoming.thread_id,
        tasks_source=_bg_tasks,
        anchor_for=_bg_status_anchor,
        settings_source=_load_progress_settings,
        persistence_path=_PROGRESS_PERSISTENCE_PATH,
        idle_source=_bg_session_idle,
    )
    bg_status_scope = anyio.CancelScope()

    async def _bg_after_turn() -> None:
        try:
            await bg_status.after_turn()
        except Exception:  # noqa: BLE001 — the status message is best-effort
            logger.warning("background_status.after_turn_failed", exc_info=True)

    async def _run_bg_status() -> None:
        try:
            with bg_status_scope:
                await bg_status.run()
        except cancel_exc_type:
            return

    def _consolidating() -> bool:
        settings = bg_status.settings()
        return bool(getattr(settings, "consolidate_wake_turns", True))

    def _substantive_actions(tracker: ProgressTracker) -> int:
        # Tools, approvals and questions — not thinking / rate-limit notes,
        # nor a few read-only result-collection calls (#813).
        return count_substantive_actions(a.action for a in tracker.snapshot().actions)

    def _turn_task_descriptors(
        detail: dict[str, Any] | None,
    ) -> tuple[list[str], dict[str, int]]:
        if not isinstance(detail, dict):
            return [], {}
        task_ids = [t for t in detail.get("task_ids", []) if isinstance(t, str)]
        raw_gens = detail.get("task_generations")
        task_generations = (
            {
                k: v
                for k, v in raw_gens.items()
                if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool)
            }
            if isinstance(raw_gens, dict)
            else {}
        )
        return task_ids, task_generations

    async def _fold_wake_turn(ctx: _TurnCtx, completed: CompletedEvent) -> bool:
        detail = ctx.detail or {}
        task_ids, task_generations = _turn_task_descriptors(detail)
        target = bg_status.fold_target_for(
            task_ids=task_ids, task_generations=task_generations
        )
        if target is None or not _consolidating():
            return False
        already = bool(detail.get("already_announced"))
        batch_announced = bg_status.is_batch_announced(target, task_ids=task_ids)
        decision = wake_fold_decision(
            reason=ctx.reason,
            ok=completed.ok and not completed.error,
            answer=completed.answer or "",
            substantive_actions=_substantive_actions(ctx.tracker),
            already_announced=already,
            live_tasks_remaining=len(live_shown(_bg_tasks())),
            batch_announced=batch_announced,
        )
        # #813: the wake turn(s) the runner paired this task's end with.
        announced_turns = [
            t
            for t in detail.get("announced_turns", [])
            if isinstance(t, int) and not isinstance(t, bool)
        ]
        if decision != "fold" and already:
            # The finish this turn restates was folded silently as an
            # unattributed ack (the ack turn raced the task's end): that ack
            # belongs on the task's row, whatever this turn's own outcome.
            # (A breakout's push comes from _promote_quiet_breakout.)
            await bg_status.attribute_turn_notes(
                task_ids,
                announced_turns,
                task_generations=task_generations,
            )
        folded = decision == "fold" and await bg_status.fold(
            completed.answer or "",
            task_ids=task_ids,
            already_announced=already,
            turn=ctx.turn,
            announced_turns=announced_turns,
            task_generations=task_generations,
        )
        if decision == "fold" and not folded and batch_announced:
            # An ack the status message couldn't take, after the batch has
            # pushed: deliver it, but never as a second push for a no-op.
            ctx.notify = False
        logger.info(
            "live_turn.fold_decision",
            turn=ctx.turn,
            reason=ctx.reason,
            decision=decision,
            folded=folded,
        )
        return folded

    # #890: the first wake-turn error final of a latched usage limit (its
    # head line, message ref, rendered text and how many repeats folded in).
    capped_wake_error: dict[str, Any] = {}

    def _capped_wake_error_head(ctx: _TurnCtx, completed: CompletedEvent) -> str | None:
        """#890: the error's first line when this failed turn is a background
        wake on a latched usage limit (the runner's ``usage_limit_latched``),
        else None. A user's own follow-up always gets its own reply."""
        if ctx.reason not in FOLDABLE_REASONS:
            return None
        if (completed.usage or {}).get("usage_limit_latched") is not True:
            return None
        head = str(completed.error or "").split("\n", 1)[0].strip()
        return head or None

    async def _coalesce_capped_wake_error(ctx: _TurnCtx, head: str) -> bool:
        """#890: fold a repeat of the latched limit error into the first one —
        an edit with a counter, no new message, no push. False (deliver as
        usual) when there is no first error with the same head, or the edit
        failed."""
        if capped_wake_error.get("head") != head:
            return False
        repeats = int(capped_wake_error.get("repeats", 0)) + 1
        word = "wake-up" if repeats == 1 else "wake-ups"
        rendered = _insert_footer_line(
            capped_wake_error["rendered"],
            # Emoji first, as every footer line (``parse_context_line``).
            f"\n\N{BELL} +{repeats} more background {word} hit the same limit",
        )
        try:
            # #823: this edits an error final — say so on a failure line.
            with message_kind("final"):
                edited = await cfg.transport.edit(
                    ref=capped_wake_error["ref"], message=rendered
                )
        except Exception:  # noqa: BLE001 — fall back to its own message
            logger.warning("live_turn.capped_repeat_edit_failed", exc_info=True)
            edited = None
        if edited is None:
            capped_wake_error.clear()
            return False
        capped_wake_error["repeats"] = repeats
        logger.info(
            "live_turn.capped_repeat_folded",
            turn=ctx.turn,
            reason=ctx.reason,
            repeats=repeats,
        )
        return True

    def _promote_quiet_breakout(ctx: _TurnCtx) -> None:
        """#785/#1950: while consolidating, a wake turn that is delivered as
        its own message (any non-fold outcome — report, long answer, tools,
        approval, error, a budget notice) pushes if its batch hasn't pushed
        yet. Its ``already_announced`` flag (router: no push) may refer to a
        finish that was only folded silently — or was paired with an unrelated
        ``unknown`` turn, including when opening a new panel failed so no
        matching fold target exists (``task_finished`` only, so unpanelled
        ``monitor_event`` ticks remain silent) — so it must never leave a
        batch with content but no push. Conversely, a quiet ``task_finished``
        repeat whose reported ``(task_id, generation)`` instances already
        pushed stays silent even while another panel is active, so it neither
        pushes twice nor consumes that panel's breakout."""
        detail = ctx.detail or {}
        if ctx.notify or ctx.reason not in FOLDABLE_REASONS or not _consolidating():
            return
        task_ids, task_generations = _turn_task_descriptors(detail)
        target = bg_status.fold_target_for(
            task_ids=task_ids, task_generations=task_generations
        )
        if target is not None and not bg_status.is_foreign_active_recovery(
            target,
            task_ids=task_ids,
            reason=ctx.reason,
            already_announced=bool(detail.get("already_announced")),
        ):
            if bg_status.is_batch_announced(target, task_ids=task_ids):
                return
            if (
                ctx.reason == "task_finished"
                and task_ids
                and bg_status.is_unpanelled_announced(
                    task_ids=task_ids,
                    task_generations=task_generations,
                )
            ):
                return
        else:
            if ctx.reason != "task_finished" or not task_ids:
                return
            announced_turns = [
                t
                for t in detail.get("announced_turns", [])
                if isinstance(t, int) and not isinstance(t, bool)
            ]
            if bg_status.is_unpanelled_announced(
                task_ids=task_ids,
                task_generations=task_generations,
                announced_turns=announced_turns,
            ):
                return
        ctx.notify = True
        logger.info(
            "live_turn.push_promoted",
            turn=ctx.turn,
            reason=ctx.reason,
            already_announced=bool(detail.get("already_announced")),
        )

    def _bg_close_reason() -> str | None:
        engine_state = getattr(edits.stream, "engine_state", None)
        reason = getattr(engine_state, "live_close_reason", None)
        if isinstance(reason, str):
            return reason
        if isinstance(getattr(engine_state, "live_exit_cause", None), str):
            return "died"  # #1001: the process died without a close
        if running_task is not None and running_task.cancel_requested.is_set():
            return "cancel"
        return None

    cancel_exc_type = anyio.get_cancelled_exc_class()
    edits_scope = anyio.CancelScope()

    async def _show_starting() -> None:
        """#1716: turn the "queued" placeholder into "starting" while the
        engine launches, and adopt the new card if the edit failed (#103).

        Repaints wait for it, and so does the final (``stop_repaints`` takes
        the same lock), so "starting" never lands over either. Shielded, as a
        replacement card cut off mid-send would stay in the chat untracked.
        """
        nonlocal progress_ref, task_ref
        async with edits._edit_lock:
            if edits._finalizing:
                return  # the final replaces the placeholder itself
            edits.starting_card = True
            try:
                with anyio.move_on_after(_STARTING_CARD_TIMEOUT_S, shield=True):
                    state = await _send_starting_card()
                    if state.ref is None:
                        return  # keep the placeholder: the final retires it
                    progress_ref = edits.progress_ref = state.ref
                    edits.last_rendered = state.last_rendered
                    if (
                        running_task is not None
                        and running_tasks is not None
                        and task_ref is not None
                        and running_tasks.get(task_ref) is running_task
                    ):
                        running_tasks.pop(task_ref)
                        task_ref = state.ref
                        running_tasks[task_ref] = running_task
            except Exception:  # noqa: BLE001 — the card is best-effort
                logger.warning("progress.starting_card_failed", exc_info=True)
            finally:
                edits.starting_card = False

    async def run_edits() -> None:
        try:
            with edits_scope:
                if has_placeholder:
                    await _show_starting()
                await edits.run()
        except cancel_exc_type:
            # Edits are best-effort; cancellation should not bubble into the task group.
            return

    outcome = RunOutcome()
    error: Exception | None = None

    async with anyio.create_task_group() as tg:
        tg.start_soon(run_edits)
        tg.start_soon(_run_bg_status)
        turn_task_group["tg"] = tg
        turn_router.bind_task_group(tg)

        try:
            await _hold_for_ram(
                cfg,
                runner,
                resume_token=resume_token,
                running_task=running_task,
                incoming=incoming,
                user_ref=user_ref,
            )
            launch = functools.partial(
                run_runner_with_cancel,
                runner,
                resume_token=resume_token,
                edits=edits,
                running_task=running_task,
                on_thread_known=on_thread_known,
                channel_id=incoming.channel_id,
                on_completed=_on_run_completed,
                turn_router=turn_router,
                deliver_error_early=_deliver_error_early,
                on_started=_subscribe_live_notices,
                on_delivered=_after_run_delivered,
                run_since=run_outbox_since,  # #1412
                on_spawn=on_spawn,
            )
            with hold_over_retry():
                outcome = await launch(prompt=runner_text)
                while (
                    change := outcome.stricter
                ) is not None and not outcome.cancelled:
                    # #1915: nothing was launched. The caller resets the options.
                    from .runners.run_options import set_run_options

                    set_run_options(change.options)
                    if label := _passed_mode(runner):
                        progress_tracker.meta = {
                            **(progress_tracker.meta or {}),
                            "permissionMode": label,
                        }
                    await edits.on_event(_mode_row(runner.engine, change.note))
                    outcome = await launch(prompt=_prepare_text())
            if (
                on_spawn is not None
                and outcome.completed is not None
                and prespawn_blocked_reason(outcome.completed.usage) is not None
            ):
                on_spawn(False)
        except Exception as exc:
            error = exc
            logger.exception(
                "handle.runner_failed",
                error=str(exc),
                error_type=exc.__class__.__name__,
            )
        finally:
            # #776: an unfinished follow-up turn (session closed mid-turn)
            # still gets a final so its progress message isn't orphaned.
            with anyio.move_on_after(60, shield=True):
                await turn_router.aclose(_bg_close_reason())
                await _resolve_unrun_followups()
                # #777: never leave a status message saying "running".
                try:
                    await bg_status.aclose(_bg_close_reason())
                except Exception:  # noqa: BLE001
                    logger.warning("background_status.close_failed", exc_info=True)
            bg_status_scope.cancel()
            unregister_live_count_source(_bg_count_token)
            if running_task is not None and running_tasks is not None:
                running_task.done.set()
                if not outcome.cancelled or _goal_to_settle() is None:
                    running_task.session_free.set()
                if task_ref is not None and running_tasks.get(task_ref) is running_task:
                    running_tasks.pop(task_ref, None)
            if not outcome.cancelled and error is None:
                # Give pending progress edits a chance to flush if they're ready.
                await anyio.lowlevel.checkpoint()
            # Clean up any remaining ephemeral notification messages.
            await edits.delete_ephemeral()
            await edits.drop_starting_card()
            edits_scope.cancel()
    turn_task_group["tg"] = None  # it takes no more tasks
    await _close_dead_cards(cfg.transport, resume_token, outcome.resume)

    # #810 (D-9): one release for every way out of the run below — final,
    # error, cancel, and the auto-resend / auto-continue / stream-idle retry
    # re-entries (which never finalise the original progress message; they
    # only stop a restart from relabelling it). The finally runs after each
    # branch's final / cancel send, preserving the #149 ordering. An
    # exception escaping here may mean that send never landed, so the entry
    # is kept for the restart cleanup to relabel. The re-entries also release
    # right after their notice lands and before recursing: an exception from
    # the nested run must not keep THIS (already-noticed) entry alive.
    release_reason: str | None = "final"
    try:
        elapsed = clock() - started_at

        if error is not None and final_delivery["sent"]:
            release_reason = "error_after_final"
            # #591: the answer was already delivered before the teardown error —
            # don't overwrite the delivered final message with an error render.
            logger.warning(
                "handle.error_after_final_delivery",
                error=str(error),
                error_type=error.__class__.__name__,
                elapsed_s=round(elapsed, 2),
            )
            return

        if error is not None:
            release_reason = "error"
            _journal(
                "error",
                ok=False,
                error=f"{error.__class__.__name__}: {error}",
                session_id=outcome.resume.value if outcome.resume else None,
                elapsed_s=elapsed,
            )
            sync_resume_token(progress_tracker, outcome.resume)
            raw_err = _format_error(error)
            hint = _get_error_hint(raw_err) or FALLBACK_HINT
            # #1065: a runner exception can quote a user-typed value (the
            # "emitted session id … but expected …" check) or a path, so the
            # card gets the shared stderr sanitiser (#1033: URLs incl. their
            # query string, then absolute paths). The log keeps the raw text.
            # #1439: and credential-shaped tokens masked, as on the final card.
            err_body = _sanitise_stderr(redact_error_secrets(raw_err))
            if hint:
                err_body = f"\N{ELECTRIC LIGHT BULB} {hint}\n\n```\n{err_body}\n```"
            else:
                err_body = f"```\n{err_body}\n```"
            state = _card_snapshot(
                progress_tracker,
                resume_formatter=runner.format_resume,
                context_line=context_line,
            )
            final_rendered = effective_presenter.render_final(
                state,
                elapsed_s=elapsed,
                status="error",
                answer=err_body,
            )

            # Append the engine's subscription-usage footer (even on error)
            final_rendered = await _append_subscription_footer(
                runner,
                final_rendered,
                engine_state=getattr(edits.stream, "engine_state", None),
            )

            logger.debug(
                "handle.error.rendered",
                error=err_body,
                rendered=final_rendered.text,
            )
            await send_result_message(
                cfg,
                channel_id=incoming.channel_id,
                reply_to=user_ref,
                progress_ref=progress_ref,
                message=final_rendered,
                notify=False,
                edit_ref=progress_ref,
                replace_ref=progress_ref,
                delete_tag="error",
                thread_id=incoming.thread_id,
            )
            return

        if outcome.cancelled and final_delivery["sent"]:
            release_reason = "cancelled_after_delivery"
            # #591: the run completed and its answer was delivered before the
            # user's /cancel landed (the channelo msg-5815 shape — a cancel of
            # an already-done run). The cancel only tears the subprocess down;
            # the delivered answer must not be replaced by a "cancelled" render.
            logger.info(
                "handle.cancelled_after_delivery",
                resume=outcome.resume.value if outcome.resume else None,
                elapsed_s=elapsed,
            )
            # #1412: the time limit stopped the background work the held
            # first-result line was waiting on.
            deferred = journal_state["deferred"]
            if (
                deferred is not None
                and running_task is not None
                and running_task.stop_reason == "max_elapsed"
                and not running_task.stopped_idle
            ):
                _journal(
                    **{
                        **deferred,
                        "outcome": "max_elapsed",
                        "ok": False,
                        "elapsed_s": elapsed,
                    }
                )
            await _settle_stopped_goal()
            return

        if outcome.cancelled:
            release_reason = "cancelled"
            # #1084: a resumed run cancelled after it started but before any
            # event never saw its StartedEvent; the card still names the
            # session it was resuming. A /continue token names none (its
            # empty value would render a bare "resume" line), so it is skipped.
            resume = sync_resume_token(
                progress_tracker,
                _session_token(outcome.resume) or _session_token(resume_token),
            )
            logger.info(
                "handle.cancelled",
                resume=resume.value if resume else None,
                elapsed_s=elapsed,
            )
            if (
                outcome.completed is not None
                and resume is not None
                and run_accounting is None
            ):
                # #1792: ended by the engine's own interrupt (an approval was
                # waiting, a time limit), so the total came with a result that
                # no final accounts for.
                _apply_token_delta(
                    runner.engine,
                    resume.value,
                    outcome.completed.usage,
                    resumed=resume_token is not None,
                )
            # #1125: a trigger's time limit stopped it, not a user.
            time_limit = running_task is not None and (
                running_task.stop_reason == "max_elapsed"
            )
            stop_reason = "max_elapsed" if time_limit else "cancelled"
            _journal(
                stop_reason,
                ok=False,
                session_id=resume.value if resume else None,
                elapsed_s=elapsed,
            )
            state = _close_cancelled_actions(
                _card_snapshot(
                    progress_tracker,
                    resume_formatter=runner.format_resume,
                    context_line=context_line,
                ),
                channel_id=incoming.channel_id,
            )
            if outcome.completed is None:
                _record_export_cancelled(
                    resume, reason=stop_reason, channel_id=incoming.channel_id
                )
            # #1061: an engine holding its answer for background work
            # (Antigravity) says where the answer went.
            if (hold := _engine_note(edits.stream, "cancelled_hold_note")) is not None:
                state = dataclasses.replace(state, background=escape_markdown(hold))
                logger.info("handle.cancelled_during_hold")
            final_rendered = effective_presenter.render_progress(
                state,
                elapsed_s=elapsed,
                label=_TIME_LIMIT_LABEL if time_limit else "`cancelled`",
            )
            try:
                await send_result_message(
                    cfg,
                    channel_id=incoming.channel_id,
                    reply_to=user_ref,
                    progress_ref=progress_ref,
                    message=final_rendered,
                    # #1125: nobody asked for this stop, so the chat is told.
                    # #1412: as a new message replacing the card — an edit of
                    # the card would not push.
                    notify=time_limit,
                    edit_ref=None if time_limit else progress_ref,
                    replace_ref=progress_ref,
                    delete_tag="cancel",
                    thread_id=incoming.thread_id,
                )
            finally:
                await _settle_stopped_goal()
            return

        if outcome.completed is None:
            raise RuntimeError("runner finished without a completed event")

        completed = outcome.completed
        run_ok = completed.ok

        # --- Auto-resend: #596 empty-result no-op resume / #631 (W1) quarantine-and-fresh ---
        # _deliver_final already delivered the "↻ retrying automatically…" notice
        # (early, ~5s in). Now that the run generator has fully returned (the
        # empty run's subprocess is done), resend the ORIGINAL prompt once.
        # #631: the resumed session may be POISONED — an upstream dangling turn
        # left over from a forced teardown will keep returning empty 0-turn
        # resumes if resumed again. When empty_resume_fresh is on (default),
        # clear the stored token, quarantine the poisoned session id so it is
        # never resumed again, and re-run the ORIGINAL prompt as a FRESH session
        # (resume=None). When the flag is off, preserve the exact #596
        # same-session resend behaviour. Single-shot via _empty_resent_count;
        # mutually exclusive with auto-continue (that fires only when there was
        # no result at all).
        if _empty_resend_due():
            release_reason = "auto_resend"
            _er_settings = _load_auto_continue_settings()
            # Fall back to the original resume_token so a completion that omits a
            # resume value never silently starts a FRESH session by accident.
            _poison = completed.resume or outcome.resume or resume_token
            if _er_settings.empty_resume_fresh and _poison is not None:
                # #631 W1: clear the stored session token and quarantine the
                # poisoned session id, then retry as a FRESH session.
                if on_resume_failed is not None:
                    try:
                        await on_resume_failed(_poison)
                    except Exception:  # noqa: BLE001
                        logger.debug("session.clear_failed", exc_info=True)
                if _qstore is not None:
                    try:
                        _qstore.quarantine(
                            runner.engine,
                            _poison.value,
                            reason="empty_zero_turn_resume",
                        )
                    except Exception:  # noqa: BLE001 — a store failure must
                        # never crash message handling; the other quarantine
                        # call sites in this function already tolerate this.
                        logger.debug("session.quarantine_failed", exc_info=True)
                logger.warning(
                    "session.auto_resend_fresh",
                    old_session_id=_poison.value,
                    engine=runner.engine,
                    attempt=_empty_resent_count + 1,
                )
                _er_resume = None
            else:
                # Legacy same-session path (flag off): preserve #596 behaviour
                # byte-for-byte.
                _er_resume = _poison
                logger.warning(
                    "session.auto_resend_empty",
                    session_id=_er_resume.value if _er_resume else None,
                    engine=runner.engine,
                    attempt=_empty_resent_count + 1,
                )
            # #810: the "↻ retrying" notice is already delivered — release
            # now, so a nested run that raises (drain cancel included) can't
            # leave this message for a restart to relabel.
            _release_progress(progress_ref, reason=release_reason)
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(
                    channel_id=incoming.channel_id,
                    message_id=incoming.message_id,
                    text=incoming.text,
                    reply_to=incoming.reply_to,
                    thread_id=incoming.thread_id,
                ),
                resume_token=_er_resume,
                context=context,
                context_line=context_line,
                strip_resume_line=strip_resume_line,
                running_tasks=running_tasks,
                on_thread_known=on_thread_known,
                on_resume_failed=on_resume_failed,
                clock=clock,
                # #631 (T6): thread the resolved store through so an
                # injected/singleton store survives this recursive re-entry.
                quarantine_store=_qstore,
                # #924: the dispatch's outbox cutoff survives the re-entry.
                outbox_since=run_outbox_since,
                _outbox_sent=outbox_sent,
                may_start=may_start,
                # Carry ALL recovery counters so an alternating empty-resume ↔
                # auto-continue ↔ stream-idle-retry chain can't reset another
                # guard and loop.
                _auto_continued_count=_auto_continued_count,
                _empty_resent_count=_empty_resent_count + 1,
                _stream_idle_retried_count=_stream_idle_retried_count,
            )
            return
        # --- End auto-resend ---

        # --- Auto-continue: mitigate Claude Code bug #34142/#30333 ---
        # When Claude Code's turn state machine incorrectly ends a session
        # after receiving tool results (last JSONL event is "user" type),
        # auto-resume so the user doesn't have to manually continue.
        ac_settings = _load_auto_continue_settings()
        _ac_resume = completed.resume or outcome.resume
        _ac_last_event = edits.stream.last_event_type if edits.stream else None
        _ac_proc_rc = edits.stream.proc_returncode if edits.stream else None
        # #591: a run whose answer was already delivered can never need the
        # auto-continue salvage.
        # #716: this delivery check used to be described as "belt-and-braces"
        # against a predicate that "already excludes last_event_type ==
        # 'result'". That had it backwards — the predicate read a *running*
        # value that says nothing about whether the run reached its result, so
        # on the 106 nsd runs that ended `last_event_type=user` while healthy,
        # `final_delivery["sent"]` was the ONLY thing holding the line. The
        # predicate now discriminates on its own via `saw_result`; this stays
        # as a genuine second gate, not a redundant one.
        # #900: the gate itself is ``_auto_continue_due``, shared with the
        # live-session early error delivery.
        if not final_delivery["sent"] and _auto_continue_due(
            completed, outcome, ac_settings
        ):
            release_reason = "auto_continue"
            # #568: emit the fields a future narrowing decision would need.
            # The two upstream defects this mitigates are indistinguishable at
            # this point, so rather than guess we record the cohort markers and
            # let fleet data decide. `background_observed` in particular is the
            # candidate discriminator for the NOT_PLANNED claude-code#30333 path
            # (which is scoped to background subagents) — measure how many
            # successful salvages have it False before ever gating on it.
            # #640: `proc_returncode` was previously absent, which is why the
            # broken signal-death guard needed log-line correlation to detect.
            _ac_es = (
                getattr(edits.stream, "engine_state", None) if edits.stream else None
            )
            logger.warning(
                "session.auto_continue",
                session_id=_ac_resume.value if _ac_resume else None,
                engine=runner.engine,
                last_event_type=_ac_last_event,
                attempt=_auto_continued_count + 1,
                max_retries=ac_settings.max_retries,
                proc_returncode=_ac_proc_rc,
                background_observed=bool(
                    getattr(edits.stream, "background_observed", False)
                    or getattr(_ac_es, "background_observed", False)
                ),
                event_count=getattr(edits.stream, "event_count", None),
            )

            # #551 Tier 0: deliver outbox files from subprocess 1 BEFORE
            # subprocess 2 spawns. Without this, any files the agent wrote
            # to ``.untether-outbox/`` during the stuck-after-tool-results
            # window are orphaned (subprocess 2 starts fresh and the
            # original outbox is never scanned). ~3.6% silent loss observed
            # on lba-1 before this fix. Failure to deliver must NOT block
            # auto-continue itself \u2014 the recovery is more important than
            # any single batch of files.
            _ac_oc = _load_outbox_settings(cfg)
            if cfg.send_file is not None and _ac_oc is not None:
                from .telegram.outbox_delivery import deliver_outbox_files
                from .utils.paths import get_run_base_dir

                _run_root = get_run_base_dir()
                if _run_root is not None:
                    _oc = _ac_oc
                    _send_after, _archive_before = _outbox_cutoffs(_oc, _run_root)
                    try:
                        result = await deliver_outbox_files(
                            send_file=cfg.send_file,
                            channel_id=incoming.channel_id,
                            thread_id=incoming.thread_id,
                            reply_to_msg_id=user_ref.message_id,
                            run_root=_run_root,
                            outbox_dir=_run_outbox_dir(_oc),
                            deny_globs=_oc.deny_globs,
                            max_download_bytes=_oc.max_download_bytes,
                            max_files=_oc.outbox_max_files,
                            cleanup=_oc.outbox_cleanup,
                            deliver_directories=getattr(
                                _oc, "outbox_deliver_directories", "off"
                            ),
                            send_after=_send_after,
                            archive_before=_archive_before,
                            seen=outbox_seen,
                            sent_keys=outbox_sent,
                            keep_folder=True,
                        )
                        logger.info(
                            "outbox.delivered_pre_auto_continue",
                            sent=len(result.sent),
                            skipped=len(result.skipped),
                            cleaned=result.cleaned,
                        )
                        # #524 rc20 follow-up: surface skipped items from the
                        # pre-auto-continue scan too. Without this, agents that
                        # write a directory (e.g. ``guides/``) and then hit the
                        # stuck-after-tool-results recovery never tell the user
                        # the deliverable existed — the directory is left in
                        # place for subprocess 2 to re-find, but the user sees
                        # nothing in chat about the first attempt.
                        await _surface_outbox_skipped(
                            cfg,
                            incoming,
                            user_ref,
                            result.skipped,
                            _oc,
                            result=_untold(result),
                        )
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "outbox.auto_continue_delivery_failed", exc_info=True
                        )

            # #551 Tier 1: reworded notice signals recovery, not failure.
            # The \ud83d\udd01 prefix distinguishes auto-resume from a fresh start
            # and discourages users from /cancel-ing the salvage.
            notice = _format_auto_continue_notice(_auto_continued_count)
            notice_msg = RenderedMessage(text=notice, extra={})
            await cfg.transport.send(
                channel_id=incoming.channel_id,
                message=notice_msg,
                options=SendOptions(
                    reply_to=user_ref,
                    notify=True,
                    thread_id=incoming.thread_id,
                ),
            )
            # #810: release only after the notice send (#149), and before
            # the nested run — its failure must not relabel this message.
            _release_progress(progress_ref, reason=release_reason)
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(
                    channel_id=incoming.channel_id,
                    message_id=incoming.message_id,
                    text="continue",
                    reply_to=incoming.reply_to,
                    thread_id=incoming.thread_id,
                ),
                resume_token=_ac_resume,
                context=context,
                context_line=context_line,
                strip_resume_line=strip_resume_line,
                running_tasks=running_tasks,
                on_thread_known=on_thread_known,
                on_resume_failed=on_resume_failed,
                clock=clock,
                # #631 (T6): thread the resolved store through so an
                # injected/singleton store survives this recursive re-entry.
                quarantine_store=_qstore,
                # #924: files subprocess 1 wrote stay fresh for subprocess 2.
                outbox_since=run_outbox_since,
                _outbox_sent=outbox_sent,
                may_start=may_start,
                _auto_continued_count=_auto_continued_count + 1,
                # Carry the other recovery guards so they can't be reset by an
                # interleaved auto-continue (see #596 auto-resend / #572 retry).
                _empty_resent_count=_empty_resent_count,
                _stream_idle_retried_count=_stream_idle_retried_count,
            )
            return
        # --- End auto-continue ---

        # --- #572: bounded auto-retry for Type-A stream-idle timeouts ---
        # A Type-A failure is a mid-generation SSE stall after real output began
        # (#438: num_turns >= 1, duration_api_ms > 0) — transient upstream flake.
        # When [watchdog] stream_idle_auto_retry is on (default OFF), auto-resume
        # the session instead of surfacing a terminal error with only a "raise
        # the timeout" hint. Type-B (cold-start zero-byte stall) NEVER retries —
        # retrying hammers a down API. Error finals ride the post-return path
        # (the #591 early delivery is ok=True-only; #900's live-session early
        # error delivery holds any result this gate would act on), so
        # returning here fully suppresses the terminal error message. The
        # retry re-enters handle_message as a normal resumed run — quarantine
        # divert, session-owner serialisation and the RAM guard apply to it
        # exactly as to a user-initiated run. Budgets: it skips
        # ``_run_engine``, so the #896 daily gate does NOT refuse it (like
        # auto-continue and the empty-resume resend, it salvages a run that
        # already started). What applies is the read-only guard in
        # ``_stream_idle_retry_due`` (no retry once the failed run hit a
        # per-run or daily limit), then the nested run's own post-result
        # accounting (daily total, alerts) and its "Stop at limit" per-run
        # stop, counted from the retry's own spend.
        _si_ws = _load_watchdog_settings()
        _si_resume = completed.resume or outcome.resume
        _si_rc = edits.stream.proc_returncode if edits.stream else None
        _si_max = getattr(_si_ws, "stream_idle_max_retries", 1) if _si_ws else 1
        if (
            not final_delivery["sent"]
            and _si_resume is not None
            and _stream_idle_retry_due(completed, outcome, _si_ws)
        ):
            release_reason = "stream_idle_retry"
            logger.warning(
                "claude.stream_idle.auto_retry",
                session_id=_si_resume.value,
                engine=runner.engine,
                attempt=_stream_idle_retried_count + 1,
                max_retries=_si_max,
                proc_returncode=_si_rc,
                num_turns=(completed.usage or {}).get("num_turns"),
                duration_api_ms=(completed.usage or {}).get("duration_api_ms"),
                total_cost_usd=(completed.usage or {}).get("total_cost_usd"),
            )
            notice_msg = RenderedMessage(
                text=_format_stream_idle_retry_notice(_stream_idle_retried_count),
                extra={},
            )
            await cfg.transport.send(
                channel_id=incoming.channel_id,
                message=notice_msg,
                options=SendOptions(
                    reply_to=user_ref,
                    notify=True,
                    thread_id=incoming.thread_id,
                ),
            )
            # #810: release only after the notice send (#149), and before
            # the nested run — its failure must not relabel this message.
            _release_progress(progress_ref, reason=release_reason)
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(
                    channel_id=incoming.channel_id,
                    message_id=incoming.message_id,
                    text="continue",
                    reply_to=incoming.reply_to,
                    thread_id=incoming.thread_id,
                ),
                resume_token=_si_resume,
                context=context,
                context_line=context_line,
                strip_resume_line=strip_resume_line,
                running_tasks=running_tasks,
                on_thread_known=on_thread_known,
                on_resume_failed=on_resume_failed,
                clock=clock,
                quarantine_store=_qstore,
                outbox_since=run_outbox_since,  # #924
                _outbox_sent=outbox_sent,
                may_start=may_start,
                # Carry the other recovery counters so an alternating chain
                # can't reset another guard and loop.
                _auto_continued_count=_auto_continued_count,
                _empty_resent_count=_empty_resent_count,
                _stream_idle_retried_count=_stream_idle_retried_count + 1,
            )
            return
        # --- End #572 stream-idle auto-retry ---

        # #591: deliver the final answer unless the early path already did.
        if not final_delivery["sent"]:
            await _deliver_final(completed, outcome)
            if budget_stop["held"]:  # #1877: they waited for this answer
                live_notices["all"] = True
                await _budget_stop_close()

        # Deliver outbox files (agent-initiated file delivery).
        # #524 rc20 follow-up: surface skipped items even when run_ok is False.
        # Delivery of *sent* files still requires a successful run (failures
        # may leave the outbox in a partially-written state), but the user
        # should always learn what the agent intended to send.
        _end_oc = _load_outbox_settings(cfg) if cfg.send_file is not None else None
        if _end_oc is not None:
            from .telegram.outbox_delivery import (
                OutboxResult,
                classify_outbox,
                deliver_outbox_files,
            )
            from .utils.paths import get_run_base_dir

            _run_root = get_run_base_dir()
            if _run_root is not None:
                _oc = _end_oc
                _send_after, _archive_before = _outbox_cutoffs(_oc, _run_root)
                _outbox_result: OutboxResult | None = None
                if run_ok is not False:
                    try:
                        _outbox_result = await deliver_outbox_files(
                            send_file=cfg.send_file,
                            channel_id=incoming.channel_id,
                            thread_id=incoming.thread_id,
                            reply_to_msg_id=user_ref.message_id,
                            run_root=_run_root,
                            outbox_dir=_run_outbox_dir(_oc),
                            deny_globs=_oc.deny_globs,
                            max_download_bytes=_oc.max_download_bytes,
                            max_files=_oc.outbox_max_files,
                            cleanup=_oc.outbox_cleanup,
                            deliver_directories=getattr(
                                _oc, "outbox_deliver_directories", "off"
                            ),
                            send_after=_send_after,
                            archive_before=_archive_before,
                            seen=outbox_seen,
                            sent_keys=outbox_sent,
                        )
                    except Exception:  # noqa: BLE001
                        logger.warning("outbox.delivery_failed", exc_info=True)
                        _outbox_result = None
                else:
                    # Failed run: skip file delivery but still scan so the user
                    # gets the 📎 Outbox skipped notice for any directory or
                    # blocked entry the agent left behind. #924: fresh entries
                    # only — no stale reporting or archiving on a failed run
                    # (stale entries wait for the next successful run).
                    try:
                        _failed_skipped = classify_outbox(
                            _run_root,
                            outbox_dir=_run_outbox_dir(_oc),
                            deny_globs=_oc.deny_globs,
                            max_download_bytes=_oc.max_download_bytes,
                            max_files=_oc.outbox_max_files,
                            send_after=_send_after,
                            archive_before=None,
                            seen=outbox_seen,
                        ).skipped
                    except Exception:  # noqa: BLE001
                        logger.debug("outbox.failed_run_scan_error", exc_info=True)
                        _failed_skipped = []
                    _outbox_result = OutboxResult(skipped=_failed_skipped)

                _outside = _outside_and_prune(_oc, _run_root)
                if _outbox_result is not None or _outside is not None:
                    await _surface_outbox_skipped(
                        cfg,
                        incoming,
                        user_ref,
                        _outbox_result.skipped if _outbox_result else [],
                        _oc,
                        result=_outbox_result and _untold(_outbox_result),
                        outside=_outside,
                    )
    except BaseException:
        release_reason = None
        raise
    finally:
        if running_task is not None:
            running_task.session_free.set()
        if release_reason is not None:
            _release_progress(progress_ref, reason=release_reason)
        # #1412: a held first-result line nothing overrode (no-op if written).
        if journal_state["deferred"] is not None:
            _journal(**journal_state["deferred"])
        if outbox_sent:
            _remove_empty_run_folder()
