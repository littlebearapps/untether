"""Runner protocol and shared runner definitions."""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterator
from contextvars import ContextVar, Token
from dataclasses import dataclass, field, replace
from typing import Any, Protocol, cast
from weakref import WeakValueDictionary

import anyio

from . import arrival_mode
from .live_sessions import idle_live_session_counts
from .logging import get_logger, log_pipeline
from .model import (
    Action,
    ActionEvent,
    CompletedEvent,
    EngineId,
    ResumeToken,
    StartedEvent,
    TurnEvent,
    UntetherEvent,
)
from .utils.env_policy import apply_run_env
from .utils.error_display import redact_error_secrets
from .utils.paths import get_run_base_dir, get_run_context
from .utils.streams import LongLine, drain_stderr, iter_bytes_lines
from .utils.subprocess import (
    kill_process,
    log_process_exit,
    manage_subprocess,
    terminate_process,
    wait_for_process,
)

_lock_logger = get_logger(__name__)

# #558 phase 03: the task group of the stderr drain task that is running an
# opt-in ``on_stderr_line`` hook. ``kill_with_escalation`` schedules its
# SIGKILL follow-up there, so the escalation never blocks draining. Set only
# inside that task (a hook runs synchronously in it).
_STDERR_HOOK_TG: ContextVar[Any] = ContextVar("untether_stderr_hook_tg", default=None)


class ResumeTokenMixin:
    engine: EngineId
    resume_re: re.Pattern[str]

    def format_resume(self, token: ResumeToken) -> str:
        if token.engine != self.engine:
            raise RuntimeError(f"resume token is for engine {token.engine!r}")
        return f"`{self.engine} resume {token.value}`"

    def is_resume_line(self, line: str) -> bool:
        return bool(self.resume_re.match(line))

    def extract_resume(self, text: str | None) -> ResumeToken | None:
        if not text:
            return None
        found: str | None = None
        for match in self.resume_re.finditer(text):
            token = match.group("token")
            if token:
                found = token
        if not found:
            return None
        _lock_logger.debug(
            "session.resume_token.found", engine=str(self.engine), session_id=found[:8]
        )
        return ResumeToken(engine=self.engine, value=found)


# Shared by every runner of an engine: a config reload puts a new one in place
# while the old one's runs go on.
_SESSION_LOCKS: WeakValueDictionary[str, anyio.Semaphore] = WeakValueDictionary()


class SessionLockMixin:
    engine: EngineId

    def lock_for(self, token: ResumeToken) -> anyio.Semaphore:
        key = f"{token.engine}:{token.value}"
        lock = _SESSION_LOCKS.get(key)
        if lock is None:
            lock = anyio.Semaphore(1)
            _SESSION_LOCKS[key] = lock
        return lock

    async def run_with_resume_lock(
        self,
        prompt: str,
        resume: ResumeToken | None,
        run_fn: Callable[[str, ResumeToken | None], AsyncIterator[UntetherEvent]],
    ) -> AsyncIterator[UntetherEvent]:
        resume_token = resume
        if resume_token is not None and resume_token.engine != self.engine:
            raise RuntimeError(
                f"resume token is for engine {resume_token.engine!r}, not {self.engine!r}"
            )
        # ``aclosing``: closing this wrapper must close the inner generator in
        # the same task. A bare ``async for`` leaves it suspended at its yield
        # (inside run_impl's task group) for the event loop to finalise in
        # another task, which raises "Attempted to exit cancel scope in a
        # different task" (rc15 integration finding; #614 closed only the
        # outermost generator).
        if resume_token is None:
            async with contextlib.aclosing(run_fn(prompt, resume_token)) as events:
                async for evt in events:
                    yield evt
            return
        lock = self.lock_for(resume_token)
        hold = _run_hold()
        if lock not in hold.locks:  # else: kept from the attempt before
            await lock.acquire()
            hold.locks.append(lock)
        try:
            async with contextlib.aclosing(run_fn(prompt, resume_token)) as events:
                async for evt in events:
                    yield evt
        finally:
            if not hold.kept():
                hold.free_locks()


# #838: ``CompletedEvent.usage`` key set by the pre-spawn guard on a block
# (value ``"concurrency"`` / ``"ram"``). The bridge reads it so a blocked
# resume never auto-clears the chat's saved session.
PRESPAWN_BLOCKED_KEY = "prespawn_blocked"
# #1032: inline-keyboard rows (``[[{"text", "callback_data"}, …], …]``) for a
# plain pre-spawn refusal (Antigravity's "Trust current config…"). The
# bridge renders only an allow-listed callback prefix and drops the rest.
PRESPAWN_BUTTONS_KEY = "prespawn_buttons"
# #1439: ``CompletedEvent.usage`` flag for an error the runner wrote itself
# with its own next step (OpenCode's auto-rejected permission, Antigravity's
# sign-in / quota / approvals cards). The bridge adds no "send your message
# again" fallback to it: resending wouldn't help.
ERROR_EXPLAINED_KEY = "error_explained"


# #981: ``CompletedEvent.usage`` key for a decision card an engine wants
# posted right after the final (Antigravity's Plan first card):
# ``{"text": str, "buttons": [[{"text", "callback_data"}, …], …]}``. The bridge
# sends it as the final's last message, after the footers. #965: Codex's
# plan-auto card is already approved: ``"auto_approve": True``, no buttons,
# and the bridge queues the approved run (``antigravity_plan.enqueue_approved``).
# ``"decided": True``: no buttons either, and nothing to queue (#1874).
REVIEW_CARD_KEY = "review_card"


def review_card(usage: dict[str, Any] | None) -> dict[str, Any] | None:
    """The well-formed review card on ``usage`` (#981), or None."""
    if not isinstance(usage, dict):
        return None
    card = usage.get(REVIEW_CARD_KEY)
    if not isinstance(card, dict):
        return None
    text = card.get("text")
    buttons = card.get("buttons")
    if not isinstance(text, str) or not text or not isinstance(buttons, list):
        return None
    if not all(isinstance(row, list) and row for row in buttons):
        return None
    if not buttons and not (card.get("auto_approve") is True or card.get("decided")):
        return None  # only a card already decided (#965 plan-auto, #1874) has none
    return card


# #1074: a card may carry ``"id"`` (the engine's own card id). The transport
# reports where it posted that card (``note_review_card_ref``), so a later
# run can retire it: ``usage[RETIRED_CARDS_KEY]`` lists ``{"id", "text"}``
# for cards that can no longer be answered, and the bridge edits each one to
# its ``text`` with no buttons.
RETIRED_CARDS_KEY = "retired_cards"
_REVIEW_CARD_REFS: dict[str, Any] = {}
_REVIEW_CARD_REFS_MAX = 256


# #1506: closing text for a card retired before the transport reported
# where it landed (still queued in the outbox); applied when it lands.
_PENDING_RETIRES: dict[str, str] = {}


def _bounded_put(store: dict[str, Any], key: str, value: Any) -> None:
    store.pop(key, None)
    store[key] = value
    while len(store) > _REVIEW_CARD_REFS_MAX:
        store.pop(next(iter(store)))


def note_review_card_ref(card_id: str, ref: Any) -> None:
    _bounded_put(_REVIEW_CARD_REFS, card_id, ref)


def review_card_ref(card_id: str) -> Any:
    return _REVIEW_CARD_REFS.get(card_id)


def pop_review_card_ref(card_id: str) -> Any:
    return _REVIEW_CARD_REFS.pop(card_id, None)


def note_pending_retire(card_id: str, text: str) -> None:
    _bounded_put(_PENDING_RETIRES, card_id, text)


def pop_pending_retire(card_id: str) -> str | None:
    return _PENDING_RETIRES.pop(card_id, None)


def retired_cards(usage: dict[str, Any] | None) -> list[tuple[str, str]]:
    """The well-formed ``(id, text)`` pairs on ``usage`` (#1074)."""
    if not isinstance(usage, dict):
        return []
    items = usage.get(RETIRED_CARDS_KEY)
    if not isinstance(items, list):
        return []
    out: list[tuple[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        card_id, text = item.get("id"), item.get("text")
        if isinstance(card_id, str) and card_id and isinstance(text, str) and text:
            out.append((card_id, text))
    return out


def prespawn_blocked_reason(usage: dict[str, Any] | None) -> str | None:
    """The guard-block reason marked on ``usage`` (#838), or None."""
    if not isinstance(usage, dict):
        return None
    reason = usage.get(PRESPAWN_BLOCKED_KEY)
    return reason if isinstance(reason, str) else None


def _idle_claude_live_session_count() -> int:
    """Idle Claude live sessions (#776) currently holding a process (#838).

    Claude's share of :func:`untether.live_sessions.idle_live_session_counts`
    (#977), which resolves the runner lazily (claude.py imports this module)
    and counts any failure as zero — diagnostics must never block. The
    pre-spawn guard reads the per-engine counts itself; this accessor is kept
    for the golden-replay harness's registry snapshot.
    """
    return idle_live_session_counts().get("claude", 0)


def _rc_label(rc: int) -> str:
    """Format exit code, adding signal name for negative rc values."""
    if rc < 0:
        try:
            name = signal.Signals(-rc).name
        except (ValueError, AttributeError):
            name = f"signal {-rc}"
        return f"rc={rc} ({name})"
    return f"rc={rc}"


# #1033: any scheme, any case (``wss://``, ``HTTPS://``), the same shape as
# ``utils/antigravity_redact._SCHEME_URL_RE``. Applied before the path
# patterns in ``_sanitise_stderr``.
_URL_RE = re.compile(r"[a-z][a-z0-9+.-]{1,20}://[^\s\"'<>]*", re.IGNORECASE)

# #208: ordered list of absolute-path patterns. More specific roots first so
# they're not partially eaten by the generic fallback. Stop chars exclude `:`
# so `path:line` stack-trace markers survive sanitisation.
_PATH_STOP = r"[^\s'\"<>:]"
_PATH_PATTERNS = [
    re.compile(rf"/home/{_PATH_STOP}+"),
    re.compile(rf"/Users/{_PATH_STOP}+"),
    re.compile(rf"/root/{_PATH_STOP}*"),
    re.compile(rf"/private/var/{_PATH_STOP}+"),
    re.compile(rf"/var/{_PATH_STOP}+"),
    # The /tmp/ literal is part of a regex used to redact paths from stderr,
    # not a hardcoded temp directory write — bandit B108 false positive.
    re.compile(rf"/tmp/{_PATH_STOP}+"),  # nosec B108
    re.compile(rf"/opt/{_PATH_STOP}+"),
    re.compile(rf"/srv/{_PATH_STOP}+"),
    re.compile(rf"/etc/{_PATH_STOP}+"),
    re.compile(rf"/usr/local/{_PATH_STOP}+"),
    re.compile(rf"/app/{_PATH_STOP}+"),
    re.compile(rf"/workspace/{_PATH_STOP}+"),
    re.compile(r"(/[\w./-]{3,}/[\w.-]+)"),
]


_TOOL_RESULT_EVENT_KIND = "tool_result"
_ASSISTANT_EVENT_KIND = "assistant"
_OTHER_EVENT_KIND = "other"

# Engine-agnostic classification of raw JSONL events for the
# stuck-after-tool_result detector (#322). See docs/reference/runners/*/
# for each engine's event shape.
_CODEX_TOOL_ITEM_TYPES = frozenset(
    {"mcp_tool_call", "command_execution", "file_change", "web_search"}
)
_OPENCODE_TOOL_STATUSES = frozenset({"completed", "error"})

# #716: the terminal frame of a run. Latched onto ``saw_result`` so
# "did this run reach its result?" is answerable independently of the
# running ``last_event_type`` — see ``JsonlStreamState.saw_result``.
_RESULT_EVENT_TYPE = "result"

# #502: control-channel traffic is stdin/stdout permission-flow (Claude
# control_request → Untether stdin control_response, and parent-initiated
# requests like mcp_status). Skip when computing last_event_type so the
# session.summary reflects the last *stream* event, not the last frame
# the parser saw. recent_events still records them for diagnostics.
# #684: ``control_cancel_request`` (the CLI withdrawing a request) is control
# traffic too — it must never become ``last_event_type``.
_CONTROL_CHANNEL_EVENT_TYPES = frozenset(
    {"control_request", "control_response", "control_cancel_request"}
)

# #812: Claude's ``--include-hook-events`` lifecycle frames
# (``{"type":"system","subtype":"hook_started|hook_progress|hook_response"}``)
# can land after the turn's ``result`` (an async hook finishing while the
# session idles). Like control traffic they must not overwrite
# ``last_event_type`` — a trailing ``system`` would break the #470
# post-result check and the auto-continue predicate — but unlike it they are
# genuine liveness (a hook doing work), so they still count towards
# ``last_stdout_at`` / ``event_count``. Ring label: ``hook:<subtype>``.
_HOOK_FRAME_SUBTYPE_PREFIX = "hook_"


def _hook_frame_subtype(raw: dict[str, Any], etype: str) -> str | None:
    if etype != "system":
        return None
    subtype = raw.get("subtype")
    if isinstance(subtype, str) and subtype.startswith(_HOOK_FRAME_SUBTYPE_PREFIX):
        return subtype
    return None


# #819: Claude's compaction frames get the same treatment as #812's hook
# frames. An auto-compaction starts right after a ``tool_result`` (last type
# ``user``); if the CLI dies mid-compaction the auto-continue predicate must
# still see ``user``, and the #470 post-result check must not see a trailing
# ``system``. ``system/status`` also carries #383's permission-mode edges,
# which arrive while a live session idles — same reasoning.
_LIVENESS_ONLY_SYSTEM_SUBTYPES = frozenset({"status", "compact_boundary"})


def _liveness_only_label(raw: dict[str, Any], etype: str) -> str | None:
    """Ring label for a frame that counts as liveness (``last_stdout_at``,
    ``event_count``) but must never become ``last_event_type`` — None for
    every other frame."""
    hook_subtype = _hook_frame_subtype(raw, etype)
    if hook_subtype is not None:
        return f"hook:{hook_subtype}"
    if etype == "keep_alive":
        return etype  # #1672: Claude's heartbeat; "receivers must ignore it"
    if etype != "system":
        return None
    subtype = raw.get("subtype")
    if subtype not in _LIVENESS_ONLY_SYSTEM_SUBTYPES:
        return None
    if subtype == "status":
        status = raw.get("status")
        return f"status:{status}" if isinstance(status, str) else "status:null"
    return str(subtype)


# #526 rc20 follow-up: shared with runner_bridge.py for paced
# ``subprocess.approval_pending`` INFO emission. The user-side stall
# detector (bridge) and the watchdog-side liveness detector (here)
# both honour the same 30-min refire window so operators see at most
# one INFO per session per 30 min of an approval-waiting state.
_APPROVAL_PENDING_REFIRE_S = 1800.0


# #697: ring-buffer labels that mean an outstanding approval has been
# resolved — the tool ran (its ``tool_result`` arrives as a ``user`` frame),
# the turn ended, or Claude answered on the control channel. Every other
# label (``rate_limit_event``, ``assistant``, ``tool:*``, ``system``) is
# transparent to the backward scan below.
# #684: a ``control_cancel_request`` resolves the wait as well — the CLI
# withdrew the request, so nothing is pending any more.
_APPROVAL_RESOLVING_EVENT_LABELS = frozenset(
    {"control_response", "control_cancel_request", "user", "result"}
)


def _turn_in_flight(stream: JsonlStreamState) -> bool:
    """True while the run's current turn is open (#1313).

    Before the first result this is every run's whole life. A live runner
    (``followup_turns``) keeps its process between turns, so after the first
    result its later turns are read from the engine state's duck-typed
    ``turn_open`` (Claude, Codex app-server, Antigravity); an idle warm
    process between turns is not in flight.
    """
    if not stream.did_emit_completed:
        return True
    if not stream.followup_turns:
        return False
    return bool(getattr(stream.engine_state, "turn_open", False))


def _approval_pending(stream: JsonlStreamState, logger: Any = None) -> bool:
    """True while the subprocess is awaiting a user approval on the control
    channel, rather than genuinely hung.

    Used by ``_subprocess_watchdog`` to demote ``subprocess.liveness_stall``
    WARN → ``subprocess.approval_pending`` INFO, mirroring the bridge-side
    ``ProgressEdits._has_pending_approval``.

    Two signals, in order of authority:

    1. The engine's own unanswered-control-request registry, reached by the
       same ``engine_state`` duck-typing the bridge uses (Claude's
       ``awaiting_user_approval`` → ``pending_control_requests_for_session``).
       It is self-cleaning and does not go stale during a long approval wait.
       Engines with no control channel simply have no probe.
    2. A backward scan of the JSONL ring buffer, kept as a True-only
       fallback for the same reason the bridge keeps its presentation-state
       check.

    #697: the scan replaces a check on ``recent_events[-1]``, which was
    positional — on nsd a ``rate_limit_event`` arriving in the same tick as
    the ``control_request`` took the last slot and flipped a 10-minute
    approval wait back to a WARN (``approval_pending=False``). That branch
    latches ``liveness_warned``, burning the run's one-shot stall canary,
    and falls through to the auto-kill check.
    """
    es = getattr(stream, "engine_state", None)
    probe = getattr(es, "awaiting_user_approval", None)
    if callable(probe):
        try:
            if probe():
                return True
        except Exception as exc:  # noqa: BLE001 - watchdog must not die
            if logger is not None:
                logger.debug("subprocess.approval_probe_failed", error=str(exc))
    for _, label in reversed(stream.recent_events):
        if label == "control_request":
            return True
        if label in _APPROVAL_RESOLVING_EVENT_LABELS:
            return False
    return False


def _background_pending(stream: JsonlStreamState, logger: Any = None) -> int:
    """How many background tasks the engine is holding its answer for (#975);
    0 when it isn't waiting on any.

    agy holds its single ``result`` — and prints nothing — until a background
    ``run_command`` finishes, which is an expected wait, not a
    liveness stall. Duck-typed like :func:`_approval_pending`:
    ``engine_state.awaiting_background()`` (bounded by the engine itself,
    after which ordinary liveness handling resumes) and, for the count,
    ``background_count()``. Engines without the probe — every one but
    Antigravity — always get 0.
    """
    es = getattr(stream, "engine_state", None)
    probe = getattr(es, "awaiting_background", None)
    if not callable(probe):
        return 0
    try:
        if not probe():
            return 0
    except Exception as exc:  # noqa: BLE001 - watchdog must not die
        if logger is not None:
            logger.debug("subprocess.background_probe_failed", error=str(exc))
        return 0
    counter = getattr(es, "background_count", None)
    try:
        count = int(counter()) if callable(counter) else 1
    except Exception:  # noqa: BLE001 - watchdog must not die
        count = 1
    return max(1, count)


def _event_type(raw: dict[str, Any]) -> str:
    """The frame's event name: ``type`` (every engine but Antigravity and
    Codex app-server), else agy's ``event`` envelope key (#558), else the
    JSON-RPC ``method`` of an app-server notification or request (#1386),
    ``"response"`` for a JSON-RPC response, else ``"unknown"``."""
    t = raw.get("type")
    if isinstance(t, str):
        return t
    e = raw.get("event")
    if isinstance(e, str):
        return e
    m = raw.get("method")
    if isinstance(m, str):
        return m
    if "id" in raw and ("result" in raw or "error" in raw):
        return "response"
    return "unknown"


# #558: agy tool steps that carry a verdict (DONE / ERROR) — the
# tool_result-equivalent for the #322 detector.
_ANTIGRAVITY_TOOL_TERMINAL_STATES = frozenset({"DONE", "ERROR"})


def _classify_antigravity_event(raw: dict[str, Any]) -> str | None:
    """agy's ``{"event": …}`` envelope (#558); None for any other shape."""
    if "type" in raw:
        return None
    event = raw.get("event")
    if event == "result":
        return _ASSISTANT_EVENT_KIND
    if event != "step_update":
        return None
    su = raw.get("step_update")
    if not isinstance(su, dict):
        return _OTHER_EVENT_KIND
    step_type = su.get("step_type")
    if step_type == "tool" and su.get("state") in _ANTIGRAVITY_TOOL_TERMINAL_STATES:
        return _TOOL_RESULT_EVENT_KIND
    if step_type == "agent_response":
        return _ASSISTANT_EVENT_KIND
    return _OTHER_EVENT_KIND


def _classify_jsonl_event(raw: Any) -> str:
    """Return "tool_result" | "assistant" | "other" for a decoded JSONL event.

    Engine-agnostic: handles Claude, Codex, OpenCode, Pi, Antigravity, and the
    deprecated Gemini and AMP. Conservative — unknown shapes return "other".
    """
    if not isinstance(raw, dict):
        return _OTHER_EVENT_KIND
    agy_kind = _classify_antigravity_event(raw)
    if agy_kind is not None:
        return agy_kind
    t = raw.get("type")
    if not isinstance(t, str):
        return _OTHER_EVENT_KIND
    # Claude / AMP: role=user message whose content contains a tool_result block
    if t == "user":
        msg = raw.get("message")
        if isinstance(msg, dict):
            content = msg.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        return _TOOL_RESULT_EVENT_KIND
        return _OTHER_EVENT_KIND
    # Pi direct tool_result events
    if t in {"tool_result", "ToolExecutionEnd"}:
        return _TOOL_RESULT_EVENT_KIND
    # Codex: item.completed (and item.updated with terminal status) for tool items
    if t in {"item.completed", "item.updated"}:
        item = raw.get("item")
        if isinstance(item, dict) and item.get("type") in _CODEX_TOOL_ITEM_TYPES:
            status = item.get("status")
            if t == "item.completed" or status in {"completed", "failed"}:
                return _TOOL_RESULT_EVENT_KIND
        # Codex agent_message completion is an assistant signal
        if (
            isinstance(item, dict)
            and item.get("type") == "agent_message"
            and t == "item.completed"
        ):
            return _ASSISTANT_EVENT_KIND
        return _OTHER_EVENT_KIND
    # OpenCode: ToolUse event (or message.part.updated) carrying a part with
    # terminal status. Normalised ToolUse shape first, then raw shape.
    if t == "ToolUse":
        state_block = raw.get("state")
        if (
            isinstance(state_block, dict)
            and state_block.get("status") in _OPENCODE_TOOL_STATUSES
        ):
            return _TOOL_RESULT_EVENT_KIND
        return _OTHER_EVENT_KIND
    if t == "message.part.updated":
        props = raw.get("properties")
        part = props.get("part") if isinstance(props, dict) else raw.get("part")
        if isinstance(part, dict) and part.get("type") == "tool":
            state_block = part.get("state")
            if (
                isinstance(state_block, dict)
                and state_block.get("status") in _OPENCODE_TOOL_STATUSES
            ):
                return _TOOL_RESULT_EVENT_KIND
        return _OTHER_EVENT_KIND
    # Assistant-turn signals (clear the tool_result latch so the detector
    # correctly sees "recovered" if the engine resumes).
    if t in {"assistant", "message.updated", "agent_message"}:
        return _ASSISTANT_EVENT_KIND
    return _OTHER_EVENT_KIND


def _sanitise_stderr(text: str) -> str:
    """Redact URLs and absolute paths from stderr before exposing to users.

    URLs go first (#1033): the generic path pattern otherwise eats a URL's
    ``//host/path``, the URL pattern no longer matches, and the query string
    (tokens, OAuth codes) survives as ``https:[path]?token=…``.
    """
    text = _URL_RE.sub("[url]", text)
    for pattern in _PATH_PATTERNS:
        text = pattern.sub("[path]", text)
    return text


# #1781: how long a run without a final waits for the rest of stderr.
_STDERR_DRAIN_GRACE_S = 0.5


def _stderr_excerpt(lines: list[str] | None, max_chars: int = 300) -> str | None:
    """First ~max_chars of captured stderr, sanitised for user display."""
    if not lines:
        return None
    # #1599: stderr can echo ``--api-key <value>`` or an env dump. Masked
    # before the cut (#1774), which could leave part of a key unrecognised.
    text = redact_error_secrets("\n".join(lines))
    if len(text) > max_chars:
        text = text[:max_chars] + "…"
    return _sanitise_stderr(text)


def _session_label(
    found_session: ResumeToken | None,
    resume: ResumeToken | None,
) -> str | None:
    """Short session ID (8 chars) with resumed/new indicator."""
    token = found_session or resume
    if token is None:
        return None
    sid = token.value[:8]
    status = "resumed" if resume is not None else "new"
    return f"{sid} · {status}"


# #1931: a /continue refused because its folder's newest session is in use.
CONTINUE_BUSY_BLOCK = "continue_busy"
CONTINUE_BUSY_TEXT = (
    "⏳ Another run is still active in this project. Let it finish (or"
    " /cancel it), then send /continue again."
)
RESUME_BUSY_TEXT = (
    "⏳ Another run is still active in this project. Let it finish (or"
    " /cancel it), then send your message again."
)
# How long a /continue waits for a run that has answered to exit.
_CONTINUE_EXIT_WAIT_S = 5.0
# How long a resume by id waits for a starting /continue to name its session,
# which may be the same one; then it's refused.
_CONTINUE_NAME_WAIT_S = 30.0


@dataclass(slots=True, eq=False)
class _FolderRun:
    ended: anyio.Event = field(default_factory=anyio.Event)
    answered: bool = False
    # A /continue: set once its session is known and locked.
    named: anyio.Event | None = None


# #1931: the runs of this process by engine and folder.
_FOLDER_RUNS: dict[tuple[str, str], list[_FolderRun]] = {}


@dataclass(slots=True, eq=False)
class _RunHold:
    """What keeps other runs off this one's conversation: its place in the
    folder, and its session locks. ``over_retry``: kept when the run is
    prepared again in a stricter mode. ``stop``: kept once it's set, as well
    (#1991). ``claimed``: see ``claim_session``."""

    over_retry: bool = False
    stop: anyio.Event | None = None
    claimed: str | None = None
    place: tuple[tuple[str, str], _FolderRun] | None = None
    locks: list[anyio.Semaphore] = field(default_factory=list)

    def stopped(self) -> bool:
        return self.stop is not None and self.stop.is_set()

    def kept(self) -> bool:
        return self.stopped() or (
            self.over_retry and isinstance(sys.exception(), arrival_mode.StricterMode)
        )

    def free_locks(self) -> None:
        while self.locks:
            self.locks.pop().release()

    def free(self) -> None:
        self.free_locks()
        if self.place is None:
            return
        key, run = self.place
        self.place = None
        if run.named is not None:
            run.named.set()
        run.ended.set()
        _FOLDER_RUNS[key].remove(run)
        if not _FOLDER_RUNS[key]:
            del _FOLDER_RUNS[key]


_RUN_HOLD: ContextVar[_RunHold | None] = ContextVar("untether_run_hold", default=None)


def _run_hold() -> _RunHold:
    if (hold := _RUN_HOLD.get()) is None:
        hold = _RunHold()
        _RUN_HOLD.set(hold)
    return hold


@contextlib.contextmanager
def hold_over_retry(stop: anyio.Event | None = None) -> Iterator[None]:
    """#1915: round a run and its retries, so nobody gets in between. ``stop``
    (#1991): set when it's stopped; what follows in here belongs to it, too."""
    hold = _RunHold(over_retry=True, stop=stop)
    token = _RUN_HOLD.set(hold)
    try:
        yield
    finally:
        hold.free()
        _RUN_HOLD.reset(token)


@contextlib.contextmanager
def hold_folder(engine: str) -> Iterator[None]:
    """#1991: round the pause of a stopped goal: a ``/continue`` in this folder
    would go on with it, so it waits as for a run that is about to exit."""
    folder = os.path.realpath(get_run_base_dir() or os.getcwd())
    key, place = (engine, folder), _FolderRun(answered=True)
    _FOLDER_RUNS.setdefault(key, []).append(place)
    try:
        yield
    finally:
        _RunHold(place=(key, place)).free()


class BaseRunner(SessionLockMixin):
    engine: EngineId
    # Claude and Antigravity look up the conversation a /continue resumes, and
    # refuse only while that one is in use (#1275, #1936).
    _OWN_CONTINUE_CHECK = False

    def run(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        return self._run_in_folder(prompt, resume)

    async def _run_in_folder(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        """#1931: a ``/continue`` names no session, so its lock comes only
        after the prompt has gone to the new process. The newest session of
        its folder is the one a run works on there: refuse it meanwhile, in
        any chat. The other way round, a resume by id waits until a
        ``/continue`` that is starting there has locked its session."""
        hold = _RUN_HOLD.get()
        if hold is None or not hold.over_retry:
            hold = _RunHold()
            _RUN_HOLD.set(hold)
        continuing = resume is not None and resume.is_continue
        if first := hold.place is None:  # else: kept from the attempt before
            folder = os.path.realpath(get_run_base_dir() or os.getcwd())
            key = (str(self.engine), folder)
            if continuing and not self._OWN_CONTINUE_CHECK:
                with anyio.move_on_after(_CONTINUE_EXIT_WAIT_S):
                    while (runs := _FOLDER_RUNS.get(key)) and all(
                        run.answered for run in runs
                    ):
                        await runs[0].ended.wait()
                if _FOLDER_RUNS.get(key):
                    _lock_logger.info("runner.continue_refused_busy", engine=key[0])
                    yield CompletedEvent(
                        engine=self.engine,
                        ok=False,
                        answer="",
                        resume=None,
                        error=CONTINUE_BUSY_TEXT,
                        usage={PRESPAWN_BLOCKED_KEY: CONTINUE_BUSY_BLOCK},
                    )
                    return
            place = _FolderRun(named=anyio.Event() if continuing else None)
            _FOLDER_RUNS.setdefault(key, []).append(place)
            hold.place = key, place
        key, mine = hold.place
        try:
            if first and resume is not None and not continuing:
                with anyio.move_on_after(_CONTINUE_NAME_WAIT_S) as wait:
                    for other in [*_FOLDER_RUNS[key]]:
                        if other.named is not None:
                            await other.named.wait()
                if wait.cancelled_caught:
                    _lock_logger.info("runner.resume_refused_busy", engine=key[0])
                    yield CompletedEvent(
                        engine=self.engine,
                        ok=False,
                        answer="",
                        resume=resume,
                        error=RESUME_BUSY_TEXT,
                        usage={PRESPAWN_BLOCKED_KEY: CONTINUE_BUSY_BLOCK},
                    )
                    return
            # ``aclosing``: see ``run_with_resume_lock``.
            async with contextlib.aclosing(self.run_locked(prompt, resume)) as events:
                async for evt in events:
                    if isinstance(evt, StartedEvent):
                        if mine.named is not None and evt.resume.value:
                            mine.named.set()
                    elif isinstance(evt, CompletedEvent):
                        mine.answered = True
                    elif isinstance(evt, TurnEvent):
                        mine.answered = evt.phase == "completed"
                    yield evt
        finally:
            mine.answered = mine.answered or hold.stopped()
            if not hold.kept():
                hold.free()

    async def run_locked(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        # A /continue token carries no session id (``value == ""``), so locking
        # it up front would key every /continue of this engine on one shared
        # ``"<engine>:"`` lock. Treat it like a new run instead: lock the real
        # session id once the StartedEvent names it (#817).
        if resume is not None and not resume.is_continue:
            async with contextlib.aclosing(
                self.run_with_resume_lock(prompt, resume, self.run_impl)
            ) as events:
                async for evt in events:
                    yield evt
            return
        if resume is not None and resume.engine != self.engine:
            raise RuntimeError(
                f"resume token is for engine {resume.engine!r}, not {self.engine!r}"
            )

        lock: anyio.Semaphore | None = None
        hold = _run_hold()
        try:
            # ``aclosing``: see ``run_with_resume_lock``.
            async with contextlib.aclosing(self.run_impl(prompt, resume)) as events:
                async for evt in events:
                    if lock is None and isinstance(evt, StartedEvent):
                        lock = self.lock_for(evt.resume)
                        if lock not in hold.locks:  # else: claimed already
                            await lock.acquire()
                            hold.locks.append(lock)
                        _lock_logger.debug(
                            "session_lock.acquired",
                            session_id=evt.resume.value,
                            engine=str(self.engine),
                        )
                    yield evt
        finally:
            if hold.locks and not hold.kept():
                hold.free_locks()
                _lock_logger.debug("session_lock.released", engine=str(self.engine))

    def claim_session(self, token: ResumeToken) -> bool:
        """For a ``/continue`` whose session ``run_impl`` has looked up: take
        its lock now, before the checks and the spawn, as a resume by id does.
        ``run_locked`` releases it. False: another run has it."""
        hold = _RUN_HOLD.get()
        lock = self.lock_for(token)
        if hold is None:  # ``run_impl`` called on its own
            return lock.value > 0
        if lock in hold.locks:
            return True  # from the attempt before
        try:
            lock.acquire_nowait()
        except anyio.WouldBlock:
            return False
        hold.free_locks()  # one of the attempt before that isn't the one now
        hold.locks.append(lock)
        hold.claimed = token.value
        if hold.place is not None and (named := hold.place[1].named) is not None:
            named.set()  # a message for another session needn't wait
        return True

    def claimed_session(self) -> str | None:
        """What an attempt before this one claimed and still holds."""
        hold = _RUN_HOLD.get()
        return hold.claimed if hold is not None and hold.locks else None

    async def run_impl(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        if False:
            yield  # pragma: no cover
        raise NotImplementedError


@dataclass(slots=True)
class JsonlRunState:
    note_seq: int = 0


@dataclass(slots=True)
class JsonlStreamState:
    expected_session: ResumeToken | None
    found_session: ResumeToken | None = None
    did_emit_completed: bool = False
    ignored_after_completed: bool = False
    jsonl_seq: int = 0
    # Activity tracking for stall diagnostics
    last_stdout_at: float = 0.0
    last_event_type: str | None = None
    last_event_tool: str | None = None
    # #716: monotonic latch — True once a ``result`` frame has been parsed.
    #
    # ``last_event_type`` is a *running* value overwritten by every non-
    # control-channel frame, so it answers "what was the last frame we saw?"
    # and NOT "did this run reach its result?". Those come apart in practice:
    # 106 healthy (``ok=True``, uncancelled) Claude runs on nsd logged
    # ``session.summary last_event_type=user``, which is the exact value
    # ``_should_auto_continue`` treats as its salvage trigger.
    #
    # Note the mechanism is NOT a frame arriving after the terminal
    # ``result`` — that is measurably impossible on this path, because the
    # ``result`` frame's CompletedEvent sets ``did_emit_completed`` and both
    # ``_iter_jsonl_events`` overrides break out of the read loop
    # immediately (verified against the real ClaudeRunner with the
    # ``trailing_user_after_result`` fake-CLI scenario: the trailing frame
    # does not even reach ``recent_events``). A ``user`` value on a completed
    # run therefore means the result frame never landed on THIS stream
    # object. Whatever the upstream reason, the discriminator the salvage
    # predicate needs is "was a result parsed", which is what this latch
    # records — set-only, so it states a fact about the run rather than
    # about frame ordering.
    saw_result: bool = False
    # #776: set by runners that keep their process live after the first
    # result (Claude control-channel mode). The base line handler then keeps
    # translating after CompletedEvent instead of dropping lines, and later
    # turns surface as TurnEvent segments.
    followup_turns: bool = False
    # #776 / #505: set when the post-exit drain had to close stdout because a
    # grandchild still held the inherited fd.
    stdout_held_after_exit: bool = False
    # #1746: stdout is fully read although the run's reader is still busy (it
    # pauses while an answer is delivered), so nothing holds the fd. Only a
    # runner that reads ahead of its consumer (Codex exec) sets it.
    stdout_eof: bool = False
    # #1746: such a reader has stopped at its memory limit until the consumer
    # catches up, so lines may be waiting in the pipe although nothing is read.
    stdout_paused: bool = False
    # #1746: the process can start another turn by itself and has no native
    # close (Codex exec with a goal), so a cancel has to stop it at once.
    starts_own_turns: bool = False
    own_turn_started: bool = False  # it has: there is a goal (#1992)
    event_count: int = 0
    recent_events: deque[tuple[float, str]] = field(
        default_factory=lambda: deque(maxlen=10)
    )
    stderr_capture: list[str] = field(default_factory=list)
    proc_returncode: int | None = None
    # #631 (W5-diag): set True at the claude.py SIGTERM site
    # (_post_result_subcountdown's sigterm_after_timeout branch) — records
    # whether a forced teardown happened during this run, for the
    # runner.empty_result diagnostic log.
    sigterm_sent: bool = False
    # #631 (W5-diag): mirrors ClaudeStreamState.background_observed (the
    # only state object `_register_background_handle` sees) onto the
    # engine-agnostic stream — see runner.py's `_handle_jsonl_line` for the
    # mirror-set and claude.py's `_register_background_handle` for the
    # source of truth. Engines without background-task awareness leave this
    # False.
    background_observed: bool = False
    # #494: subprocess.liveness_stall canary counter. Today `liveness_warned`
    # in _watchdog_loop latches after the first warning, so this is 0 or 1 per
    # run. Kept as int for forward-compat if the latch is ever relaxed; surfaced
    # in session.summary so audits can see liveness fires independently of the
    # user-facing _total_stall_warn_count.
    liveness_stalls: int = 0
    # Stuck-after-tool_result detector (#322). Engine-agnostic signal:
    # set when a tool_result-equivalent event arrives, cleared when an
    # assistant-turn-start event arrives. When non-zero and elapsed > threshold,
    # indicates Claude (or any engine) received a tool result but has not
    # emitted a follow-up assistant turn.
    last_event_kind: str = "other"
    last_tool_result_at: float = 0.0
    # #346 Engine-specific state handle for detectors that need deeper
    # signals (e.g. Claude's background-task tracking from #347). The
    # wedge detector duck-types against this — if the engine state exposes
    # `has_live_background_work()`-style info it can gate SIGTERM. Engines
    # without background-task awareness leave this None.
    engine_state: Any = None
    # #333 Task 4a: subprocess lifecycle state machine. One log per
    # transition (``subprocess.state.<name>``) gives audits a permanent
    # canary for hang-class issues even when sibling instrumentation
    # misses an edge case. ``lifecycle_state`` is monotonic in practice
    # but engines may skip states (e.g. ``streaming`` is skipped if the
    # subprocess dies before the first JSONL line).
    lifecycle_state: str = "spawned"
    lifecycle_state_entered_at: float = 0.0
    # #333 Task 4b: per-suppression-reason counter, summarised in
    # ``session.summary``. Bumped by the bridge stall detector each
    # tick a suppression branch fires (``expected_wait``,
    # ``post_result``, ``children_active``). Plain dict so the
    # slots-dataclass encoding stays trivial; bump via
    # ``counts[k] = counts.get(k, 0) + 1`` from the call site.
    stall_suppression_counts: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class RunStreamHandle:
    """Per-run binding of a spawn's ``JsonlStreamState`` and PID (#510).

    Runner instances are shared across chats, so anything stored on the
    runner (``current_stream`` / ``last_pid``) describes *the most recent
    spawn in any chat*. The bridge instead creates one handle per
    ``run_runner_with_cancel`` call and exposes it through ``_RUN_STREAM``;
    the runner's ``run_impl`` — which executes in the task iterating the run
    generator, so it inherits the bridge's context — publishes its own
    stream and PID into it via :func:`publish_run_stream`.
    """

    stream: JsonlStreamState | None = None
    pid: int | None = None
    ready: anyio.Event = field(default_factory=anyio.Event)


_RUN_STREAM: ContextVar[RunStreamHandle | None] = ContextVar(
    "untether.run_stream", default=None
)


def current_run_stream_handle() -> RunStreamHandle | None:
    return _RUN_STREAM.get()


def set_run_stream_handle(handle: RunStreamHandle | None) -> Token:
    """Bind ``handle`` as the current run's stream handle for this context.

    Must be called BEFORE the task that iterates the runner is started:
    anyio child tasks copy the context at spawn time.
    """
    return _RUN_STREAM.set(handle)


def reset_run_stream_handle(token: Token) -> None:
    _RUN_STREAM.reset(token)


@contextlib.contextmanager
def bind_run_stream_handle(handle: RunStreamHandle) -> Iterator[RunStreamHandle]:
    """Context-manager form of :func:`set_run_stream_handle`."""
    token = set_run_stream_handle(handle)
    try:
        yield handle
    finally:
        reset_run_stream_handle(token)


def publish_run_stream(stream: JsonlStreamState, pid: int | None) -> None:
    """Publish this run's stream + PID (together) to the bridge's handle.

    No-op when no handle is bound (e.g. a runner driven directly by a test
    or a CLI path that doesn't go through the bridge). Re-publishing (a
    second spawn inside one run) overwrites — it is still this run's process.
    """
    handle = _RUN_STREAM.get()
    if handle is None:
        return
    handle.stream = stream
    handle.pid = pid
    handle.ready.set()


def _guard_clauses(idle_by_engine: dict[str, int], live_runs: int) -> tuple[str, str]:
    """#1195: the pre-spawn block's idle-session clause and advice, shared by
    the concurrency and RAM messages. The runs that fill the count are often
    in other chats, so /cancel is pointed at the chat that owns the run, and
    a restart is never suggested (it is for config errors)."""
    idle_live = sum(idle_by_engine.values())
    idle_clause = ""
    if idle_live:
        # #838: named "Claude" while every idle session is Claude's.
        kind = "Claude" if idle_by_engine.get("claude", 0) == idle_live else "live"
        idle_clause = (
            f", including {idle_live} idle {kind} session(s) kept open for "
            f"background work — they close on their own"
        )
    advice = "Wait a minute and send it again"
    if live_runs:
        advice += ", or /cancel a run in the chat that started it"
    return idle_clause, advice + "."


class JsonlSubprocessRunner(BaseRunner):
    # Diagnostics only: the most recent spawn on this (shared) runner
    # instance, in ANY chat. Never cleared, and never read by the bridge —
    # per-run binding goes through ``publish_run_stream`` (#510).
    current_stream: JsonlStreamState | None = None
    last_pid: int | None = None

    def get_logger(self) -> Any:
        return getattr(self, "logger", get_logger(__name__))

    def _transition_lifecycle(
        self,
        stream: JsonlStreamState,
        new_state: str,
        logger: Any,
        *,
        pid: int | None = None,
        session_id: str | None = None,
        **extra: Any,
    ) -> None:
        """Emit a ``subprocess.state.<new_state>`` info log and update the
        stream's lifecycle pointer (Task 4a, #333).

        Idempotent: if ``new_state`` matches the current ``lifecycle_state``
        no log fires. Safe to call from anywhere — it never raises.
        """
        try:
            if stream.lifecycle_state == new_state:
                return
            now = time.monotonic()
            elapsed_since_last = (
                round(now - stream.lifecycle_state_entered_at, 1)
                if stream.lifecycle_state_entered_at
                else None
            )
            prev = stream.lifecycle_state
            stream.lifecycle_state = new_state
            stream.lifecycle_state_entered_at = now
            logger.info(
                f"subprocess.state.{new_state}",
                engine=getattr(self, "engine", None),
                pid=pid,
                session_id=session_id,
                previous_state=prev,
                elapsed_since_last_state_s=elapsed_since_last,
                **extra,
            )
        except Exception:  # noqa: BLE001
            # Lifecycle logging must never break a run.
            with contextlib.suppress(Exception):
                logger.debug("subprocess.state.transition_failed", exc_info=True)

    def command(self) -> str:
        raise NotImplementedError

    def tag(self) -> str:
        return str(self.engine)

    def build_args(
        self,
        prompt: str,
        resume: ResumeToken | None,
        *,
        state: Any,
    ) -> list[str]:
        raise NotImplementedError

    def stdin_payload(
        self,
        prompt: str,
        resume: ResumeToken | None,
        *,
        state: Any,
    ) -> bytes | None:
        return prompt.encode()

    def env(self, *, state: Any) -> dict[str, str] | None:
        return None

    def new_state(self, prompt: str, resume: ResumeToken | None) -> Any:
        return JsonlRunState()

    def start_run(
        self,
        prompt: str,
        resume: ResumeToken | None,
        *,
        state: Any,
    ) -> None:
        return None

    def pipes_error_message(self) -> str:
        return f"{self.tag()} failed to open subprocess pipes"

    def next_note_id(self, state: Any) -> str:
        try:
            note_seq = state.note_seq
        except AttributeError as exc:
            raise RuntimeError(
                "state must define note_seq or override next_note_id"
            ) from exc
        state.note_seq = note_seq + 1
        return f"{self.tag()}.note.{state.note_seq}"

    def note_event(
        self,
        message: str,
        *,
        state: Any,
        ok: bool = False,
        detail: dict[str, Any] | None = None,
    ) -> UntetherEvent:
        note_id = self.next_note_id(state)
        # #1151: a warning / error row is engine text shown on the progress
        # card (Codex's ``error`` event is the API-error JSON) — mask URL
        # userinfo, query values and credential shapes, as on the final error
        # card (#1599).
        message = redact_error_secrets(message)
        action = Action(
            id=note_id,
            kind="warning",
            title=message,
            detail=detail or {},
        )
        return ActionEvent(
            engine=self.engine,
            action=action,
            phase="completed",
            ok=ok,
            message=message,
            level="info" if ok else "warning",
        )

    def invalid_json_events(
        self,
        *,
        raw: str,
        line: str,
        state: Any,
    ) -> list[UntetherEvent]:
        # #1439: neutral wording on the progress card; the line is in the detail.
        message = f"Skipped a line from {self.tag()} that Untether couldn't read"
        return [self.note_event(message, state=state, detail={"line": line})]

    @staticmethod
    def sanitize_prompt(prompt: str) -> str:
        """Prevent flag injection by prepending a space to flag-like prompts.

        If a user prompt starts with ``-``, CLI argument parsers may interpret
        it as a flag.  Prepending a space neutralises this without altering the
        prompt semantics for the engine.
        """
        if prompt.startswith("-"):
            return f" {prompt}"
        return prompt

    @staticmethod
    def _logged_args(args: list[str], prompt: str) -> list[str]:
        """#1782: argv for the log. A runner that passes the prompt in argv
        puts it last (bare or as ``--flag=<prompt>``); it never reaches INFO."""
        if prompt and args and args[-1].endswith(prompt):
            return [*args[:-1], args[-1].removesuffix(prompt) + "<prompt redacted>"]
        return args

    def decode_jsonl(self, *, line: bytes) -> Any | None:
        text = line.decode("utf-8", errors="replace")
        try:
            return cast(dict[str, Any], json.loads(text))
        except json.JSONDecodeError:
            # Some CLIs (e.g. Gemini) mix non-JSON warnings with JSONL on
            # stdout.  Try to extract the first JSON object from the line.
            brace = text.find("{")
            if brace > 0:
                try:
                    return cast(dict[str, Any], json.loads(text[brace:]))
                except json.JSONDecodeError:
                    pass
            self.get_logger().warning(
                "runner.jsonl.decode_failed",
                engine=self.engine,
                line=text[:200],
            )
            return None

    async def iter_json_lines(
        self,
        stream: Any,
    ) -> AsyncIterator[bytes]:
        async for raw_line in iter_bytes_lines(stream):
            yield raw_line

    def long_line_events(self, line: LongLine, *, state: Any) -> list[UntetherEvent]:
        """#907: stand-in events for a JSONL line too long to read. Only its
        first bytes are left, enough for ``line.event_type``."""
        message = f"Skipped an event from {self.tag()} that was too long to read"
        return [self.note_event(message, state=state)]

    def decode_error_events(
        self,
        *,
        raw: str,
        line: str,
        error: Exception,
        state: Any,
    ) -> list[UntetherEvent]:
        message = f"Skipped an event from {self.tag()} that Untether couldn't read"
        detail = {"line": line, "error": str(error)}
        return [self.note_event(message, state=state, detail=detail)]

    def translate_error_events(
        self,
        *,
        data: Any,
        error: Exception,
        state: Any,
    ) -> list[UntetherEvent]:
        message = f"Skipped an event from {self.tag()} that Untether couldn't process"
        detail: dict[str, Any] = {"error": str(error)}
        if isinstance(data, dict):
            detail["type"] = data.get("type")
            item = data.get("item")
            if isinstance(item, dict):
                detail["item_type"] = item.get("type") or item.get("item_type")
        return [self.note_event(message, state=state, detail=detail)]

    def process_error_events(
        self,
        rc: int,
        *,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
        state: Any,
        stderr_lines: list[str] | None = None,
    ) -> list[UntetherEvent]:
        parts = [f"{self.tag()} failed ({_rc_label(rc)})."]
        session = _session_label(found_session, resume)
        if session:
            parts.append(f"session: {session}")
        excerpt = _stderr_excerpt(stderr_lines)
        if excerpt:
            parts.append(excerpt)
        message = "\n".join(parts)
        resume_for_completed = found_session or resume
        return [
            self.note_event(message, state=state),
            CompletedEvent(
                engine=self.engine,
                ok=False,
                answer="",
                resume=resume_for_completed,
                error=message,
            ),
        ]

    def stream_end_events(
        self,
        *,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
        state: Any,
        stderr_lines: list[str] | None = None,
    ) -> list[UntetherEvent]:
        parts = [f"{self.tag()} finished without a result event"]
        session = _session_label(found_session, resume)
        if session:
            parts.append(f"session: {session}")
        excerpt = _stderr_excerpt(stderr_lines)
        if excerpt:
            parts.append(excerpt)
        message = "\n".join(parts)
        resume_for_completed = found_session or resume
        return [
            CompletedEvent(
                engine=self.engine,
                ok=False,
                answer="",
                resume=resume_for_completed,
                error=message,
            )
        ]

    def translate(
        self,
        data: Any,
        *,
        state: Any,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
    ) -> list[UntetherEvent]:
        raise NotImplementedError

    def handle_started_event(
        self,
        event: StartedEvent,
        *,
        expected_session: ResumeToken | None,
        found_session: ResumeToken | None,
    ) -> tuple[ResumeToken | None, bool]:
        if event.engine != self.engine:
            raise RuntimeError(
                f"{self.tag()} emitted session token for engine {event.engine!r}"
            )
        if (
            expected_session is not None
            and not expected_session.is_continue
            and event.resume != expected_session
        ):
            message = (
                f"{self.tag()} emitted session id {event.resume.value} "
                f"but expected {expected_session.value}"
            )
            raise RuntimeError(message)
        if found_session is None:
            return event.resume, True
        if event.resume != found_session:
            message = (
                f"{self.tag()} emitted session id {event.resume.value} "
                f"but expected {found_session.value}"
            )
            raise RuntimeError(message)
        # #225: when the event carries meta, treat it as a supplementary
        # StartedEvent — engines emit these to propagate late-arriving
        # metadata (e.g. pi.py ships the model from message_end once known).
        # ProgressTracker.note_event merges meta idempotently, so re-emission
        # is safe. True duplicates (no meta) continue to be dropped.
        if event.meta:
            return found_session, True
        return found_session, False

    async def _send_payload(
        self,
        proc: Any,
        payload: bytes | None,
        *,
        logger: Any,
        resume: ResumeToken | None,
        state: Any = None,
    ) -> None:
        # ``state``: the run's own state, for runners that keep stdin open
        # and talk to the process (Codex app-server, #962).
        if payload is not None:
            assert proc.stdin is not None
            try:
                await proc.stdin.send(payload)
                await proc.stdin.aclose()
            except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                # #1781: the CLI quit before reading its prompt (a bad flag or
                # model). Its own output and exit code say why: read on.
                logger.warning("subprocess.stdin.closed_early", pid=proc.pid)
                return
            logger.info(
                "subprocess.stdin.send",
                pid=proc.pid,
                resume=resume.value if resume else None,
                bytes=len(payload),
            )
        elif proc.stdin is not None:
            await proc.stdin.aclose()

    def _decode_jsonl_events(
        self,
        *,
        raw_line: bytes,
        line: bytes,
        jsonl_seq: int,
        state: Any,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
        logger: Any,
        pid: int,
    ) -> list[UntetherEvent]:
        raw_text = raw_line.decode("utf-8", errors="replace")
        line_text = line.decode("utf-8", errors="replace")
        try:
            decoded = self.decode_jsonl(line=line)
        except Exception as exc:  # noqa: BLE001
            log_pipeline(
                logger,
                "jsonl.parse.error",
                pid=pid,
                jsonl_seq=jsonl_seq,
                line=line_text,
                error=str(exc),
            )
            return self.decode_error_events(
                raw=raw_text,
                line=line_text,
                error=exc,
                state=state,
            )
        if decoded is None:
            log_pipeline(
                logger,
                "jsonl.parse.invalid",
                pid=pid,
                jsonl_seq=jsonl_seq,
                line=line_text,
            )
            logger.info(
                "runner.jsonl.invalid",
                pid=pid,
                jsonl_seq=jsonl_seq,
                line=line_text,
            )
            return self.invalid_json_events(
                raw=raw_text,
                line=line_text,
                state=state,
            )
        try:
            return self.translate(
                decoded,
                state=state,
                resume=resume,
                found_session=found_session,
            )
        except Exception as exc:  # noqa: BLE001
            log_pipeline(
                logger,
                "runner.translate.error",
                pid=pid,
                jsonl_seq=jsonl_seq,
                error=str(exc),
            )
            return self.translate_error_events(
                data=decoded,
                error=exc,
                state=state,
            )

    def _process_started_event(
        self,
        event: StartedEvent,
        *,
        expected_session: ResumeToken | None,
        found_session: ResumeToken | None,
        logger: Any,
        pid: int,
        jsonl_seq: int,
    ) -> tuple[ResumeToken | None, bool]:
        prior_found = found_session
        try:
            found_session, emit = self.handle_started_event(
                event,
                expected_session=expected_session,
                found_session=found_session,
            )
        except Exception as exc:
            log_pipeline(
                logger,
                "runner.started.error",
                pid=pid,
                jsonl_seq=jsonl_seq,
                resume=event.resume.value,
                expected_session=expected_session.value if expected_session else None,
                found_session=prior_found.value if prior_found else None,
                error=str(exc),
            )
            raise
        if prior_found is None and emit:
            reason = (
                "matched_expected" if expected_session is not None else "first_seen"
            )
        elif prior_found is not None and not emit:
            reason = "duplicate"
        else:
            reason = "unknown"
        log_pipeline(
            logger,
            "runner.started.seen",
            pid=pid,
            jsonl_seq=jsonl_seq,
            resume=event.resume.value,
            expected_session=expected_session.value if expected_session else None,
            found_session=found_session.value if found_session else None,
            emit=emit,
            reason=reason,
        )
        return found_session, emit

    def _log_completed_event(
        self,
        *,
        logger: Any,
        pid: int,
        event: CompletedEvent,
        jsonl_seq: int | None = None,
        source: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "pid": pid,
            "ok": event.ok,
            "has_answer": bool(event.answer.strip()),
            "emit": True,
        }
        if jsonl_seq is not None:
            payload["jsonl_seq"] = jsonl_seq
        if source is not None:
            payload["source"] = source
        log_pipeline(logger, "runner.completed.seen", **payload)

    def _handle_jsonl_line(
        self,
        *,
        raw_line: bytes,
        stream: JsonlStreamState,
        state: Any,
        resume: ResumeToken | None,
        logger: Any,
        pid: int,
    ) -> list[UntetherEvent]:
        if stream.did_emit_completed and not stream.followup_turns:
            if not stream.ignored_after_completed:
                log_pipeline(
                    logger,
                    "runner.drop.jsonl_after_completed",
                    pid=pid,
                )
                stream.ignored_after_completed = True
            return []
        line = raw_line.strip()
        if not line:
            return []
        # Track raw I/O activity
        now = time.monotonic()
        stream.last_stdout_at = now
        stream.event_count += 1
        stream.jsonl_seq += 1
        seq = stream.jsonl_seq
        if isinstance(raw_line, LongLine):
            logger.warning(
                "runner.jsonl.line_too_long",
                engine=self.engine,
                pid=pid,
                jsonl_seq=seq,
                event_type=raw_line.event_type,
                bytes=raw_line.size,
            )
            events = self.long_line_events(raw_line, state=state)
            # The timeline below still sees which event it was.
            line = json.dumps({"type": raw_line.event_type or "unknown"}).encode()
        else:
            events = self._decode_jsonl_events(
                raw_line=raw_line,
                line=line,
                jsonl_seq=seq,
                state=state,
                resume=resume,
                found_session=stream.found_session,
                logger=logger,
                pid=pid,
            )
        # #631 (W5-diag): mirror Claude's background-task observation onto
        # the generic stream state. `_register_background_handle` only sees
        # the engine-specific `state` (ClaudeStreamState), not this
        # JsonlStreamState — this is the one place both are in scope after
        # translate() has had a chance to set it. Defensive getattr keeps
        # this engine-agnostic: engines whose state has no
        # `background_observed` attribute leave the mirror False forever.
        if not stream.background_observed and getattr(
            state, "background_observed", False
        ):
            stream.background_observed = True
        # #1412: Codex app-server has no ``result`` frame; its runner latches
        # the main thread's turn/completed on its own state instead.
        if not stream.saw_result and getattr(state, "saw_result", False):
            stream.saw_result = True
        # Peek at raw JSON for event timeline (engine-agnostic)
        try:
            raw_dict = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            raw_dict = None
        if isinstance(raw_dict, dict):
            etype = _event_type(raw_dict)
            etool = None
            # Cover common engine conventions for tool name
            for key in ("tool_name", "tool", "name"):
                val = raw_dict.get(key)
                if isinstance(val, str) and val:
                    etool = val
                    break
            # #558: agy nests the tool name (and the step kind) one level down.
            step_label: str | None = None
            step = raw_dict.get("step_update") if etype == "step_update" else None
            if isinstance(step, dict):
                tool_name = step.get("tool_name")
                if etool is None and isinstance(tool_name, str) and tool_name:
                    etool = tool_name
                step_type = step.get("step_type")
                step_label = f"step:{step_type}" if isinstance(step_type, str) else None
            # Also check nested item.type for Codex-style events
            item = raw_dict.get("item")
            if etool is None and isinstance(item, dict):
                itype = item.get("type")
                if isinstance(itype, str) and itype:
                    etool = itype
            # #502: skip control-channel events when updating last_event_type
            # so session.summary reflects the last stream event, not stdin/stdout
            # permission-flow traffic. recent_events still records them.
            # #812: hook lifecycle frames are skipped the same way, and so
            # are #819's compaction / status frames.
            liveness_label = _liveness_only_label(raw_dict, etype)
            if etype not in _CONTROL_CHANNEL_EVENT_TYPES and liveness_label is None:
                stream.last_event_type = etype
                stream.last_event_tool = etool
            # #716: latch the terminal frame separately from the running
            # ``last_event_type``. Set-only — never cleared.
            if etype == _RESULT_EVENT_TYPE:
                stream.saw_result = True
            if liveness_label is not None:
                label = liveness_label
            else:
                label = f"tool:{etool}" if etool else (step_label or etype)
            stream.recent_events.append((now, label))
            # Stuck-after-tool_result tracking (#322). The latch persists across
            # intervening "other" events (attachments, system hooks) and is
            # cleared only by an assistant-turn-start event so the detector
            # sees a true "tool_result arrived, no follow-up" signal.
            kind = _classify_jsonl_event(raw_dict)
            stream.last_event_kind = kind
            if kind == _TOOL_RESULT_EVENT_KIND:
                stream.last_tool_result_at = now
            elif kind == _ASSISTANT_EVENT_KIND:
                stream.last_tool_result_at = 0.0
        output: list[UntetherEvent] = []
        for evt in events:
            if isinstance(evt, StartedEvent):
                # Inject subprocess PID into meta for diagnostics
                meta = dict(evt.meta) if evt.meta else {}
                meta["pid"] = pid
                evt = replace(evt, meta=meta)
                stream.found_session, emit = self._process_started_event(
                    evt,
                    expected_session=stream.expected_session,
                    found_session=stream.found_session,
                    logger=logger,
                    pid=pid,
                    jsonl_seq=seq,
                )
                if not emit:
                    continue
            if isinstance(evt, CompletedEvent):
                stream.did_emit_completed = True
                self._log_completed_event(
                    logger=logger,
                    pid=pid,
                    event=evt,
                    jsonl_seq=seq,
                )
                output.append(evt)
                # #776: a live runner keeps translating after completion —
                # later turns arrive as TurnEvent segments in later batches.
                if stream.followup_turns:
                    continue
                break
            output.append(evt)
        return output

    async def _iter_jsonl_events(
        self,
        *,
        stdout: Any,
        stream: JsonlStreamState,
        state: Any,
        resume: ResumeToken | None,
        logger: Any,
        pid: int,
    ) -> AsyncIterator[UntetherEvent]:
        async for raw_line in self.iter_json_lines(stdout):
            for evt in self._handle_jsonl_line(
                raw_line=raw_line,
                stream=stream,
                state=state,
                resume=resume,
                logger=logger,
                pid=pid,
            ):
                yield evt
            # #505 After CompletedEvent, stop reading stdout. Otherwise a
            # child process inheriting the stdout fd (e.g. MCP server,
            # backgrounded shell) keeps the pipe open and we block on
            # iter_json_lines waiting for an EOF that never comes.
            # Audited 2026-05-10 across codex/opencode/pi/gemini/amp:
            # each engine emits exactly one terminal event, no
            # post-completion events. Mirrors Claude's override.
            if stream.did_emit_completed:
                break

    _WATCHDOG_GRACE_SECONDS: float = 5.0
    # #776: post-exit stdout drain for runners that read past the result.
    _POST_EXIT_DRAIN_SECONDS: float = 2.0
    # #1746: how long a dead process with no result may leave stdout silent
    # before it is closed. Longer than any one Telegram send may hold up the
    # reader, so unread lines aren't lost.
    _DEAD_NO_RESULT_SECONDS: float = 120.0

    _WATCHDOG_POLL_SECONDS: float = 0.5

    _LIVENESS_TIMEOUT_SECONDS: float = 600.0

    _stall_auto_kill: bool = False

    # #590: post-exit orphan sweep ([watchdog] reap_orphans, default true).
    # Refreshed per run from WatchdogSettings by the bridge.
    _reap_orphans: bool = True

    # #558 (08 §2): opt in to publishing the runner's own state as
    # ``stream.engine_state`` so the duck-typed watchdog / stall-monitor
    # probes can see it. Claude sets it from its own ``run_impl``; every
    # other runner keeps ``None`` unless it opts in here.
    _EXPOSE_ENGINE_STATE: bool = False

    # #558 phase 03 (REVIEW M2): SIGKILL follows SIGTERM after this long when
    # ``kill_with_escalation`` finds the process still alive.
    _KILL_ESCALATION_S: float = 3.0

    def on_stderr_line(self, line: str, *, state: Any, proc: Any) -> None:
        """Opt-in per-line stderr hook (#558 phase 03, REVIEW M2).

        Called from the stderr drain task for every line. It must be cheap
        and non-blocking, and may call ``self.kill_with_escalation(proc)``.
        The base runner passes a hook to ``drain_stderr`` only when a
        subclass overrides this method, so every other engine drains
        stderr exactly as before.
        """
        return

    def kill_with_escalation(self, proc: Any) -> None:
        """SIGTERM *proc* (its process group) now; SIGKILL it after
        ``_KILL_ESCALATION_S`` if it is still alive.

        Synchronous. The SIGKILL follow-up runs on the stderr hook's task
        group; called anywhere else, only the SIGTERM is sent (the
        ``manage_subprocess`` teardown still escalates on exit).
        """
        if getattr(proc, "returncode", None) is not None:
            return
        terminate_process(proc)
        tg = _STDERR_HOOK_TG.get()
        if tg is not None:
            tg.start_soon(self._escalate_kill, proc)

    async def _escalate_kill(self, proc: Any) -> None:
        timed_out = await wait_for_process(proc, timeout=self._KILL_ESCALATION_S)
        if not timed_out or proc.returncode is not None:
            return
        self.get_logger().warning(
            "subprocess.kill_escalated",
            pid=proc.pid,
            after_s=self._KILL_ESCALATION_S,
        )
        kill_process(proc)

    async def _drain_stderr_hooked(
        self,
        proc: Any,
        state: Any,
        logger: Any,
        tag: str,
        capture: list[str],
    ) -> None:
        """``drain_stderr`` with this runner's ``on_stderr_line`` hook, in a
        task group of its own that also hosts any kill escalation."""
        async with anyio.create_task_group() as hook_tg:
            token = _STDERR_HOOK_TG.set(hook_tg)
            try:
                await drain_stderr(
                    proc.stderr,
                    logger,
                    tag,
                    capture,
                    on_line=functools.partial(
                        self.on_stderr_line, state=state, proc=proc
                    ),
                )
            finally:
                _STDERR_HOOK_TG.reset(token)

    def on_spawned(self, *, state: Any, pid: int) -> None:
        """Hook called once the subprocess exists (after ``publish_run_stream``).

        No-op by default. ``translate`` never sees the process, so a runner
        that needs the PID (e.g. for a descendant snapshot) records it here.
        """

    def check_resume_value(self, value: Any) -> str:
        """*value* if this engine's CLI can take it as a resume value, else
        ``EngineArgvError`` (#1034).

        The default is the engine-neutral ``engine_argv.check_resume``. A
        runner whose CLI reads more into the value narrows it — Pi opens or
        creates a session *file* at a path (#1064), Codex starts a new
        thread for any value that isn't a known thread (#1065) — and calls
        the same method from ``build_args``, so the pre-spawn refusal and
        argv never disagree.
        """
        from .utils import engine_argv

        return engine_argv.check_resume(value)

    def _plan_not_approved_refusal(
        self, resume: ResumeToken | None
    ) -> CompletedEvent | None:
        """#1881: the run of an approved plan starts only while the approval
        stands. It can wait for minutes (its card, memory) after the checks
        before it, and a ``/cancel`` or a stricter mode may come meanwhile."""
        from .utils import antigravity_plan

        context = get_run_context()
        plan_id = context.approved_plan if context is not None else None
        if plan_id is None or antigravity_plan.carry_out(plan_id):
            return None
        overtaken = antigravity_plan.overtaken(plan_id)  # #1925
        self.get_logger().info(
            "runner.plan_not_approved",
            engine=self.engine,
            request_id=plan_id,
            overtaken=overtaken,
        )
        antigravity_plan.drop_approval(plan_id)
        return CompletedEvent(
            engine=self.engine,
            ok=False,
            answer="",
            resume=resume,
            error=antigravity_plan.OVERTAKEN_TEXT
            if overtaken
            else antigravity_plan.WITHDRAWN_TEXT,
            usage={
                PRESPAWN_BLOCKED_KEY: antigravity_plan.WITHDRAWN_BLOCK,
                RETIRED_CARDS_KEY: antigravity_plan.retire([plan_id]),
            },
        )

    def _invalid_argv_refusal(
        self, resume: ResumeToken | None
    ) -> CompletedEvent | None:
        """Refuse a model or resume value the engine CLI could parse as a
        flag (#1034), before anything spawns or registers.

        ``build_args`` raises on the same values; this turns that into one
        plain card and a log line that never echoes the raw value. A resume
        line typed in chat (``claude --resume --some-flag``), ``/model set``,
        ``[engine] model`` and a cron's ``model`` all end up here.
        """
        from .runners.run_options import get_run_options
        from .utils import engine_argv

        run_options = get_run_options()
        model = getattr(self, "model", None)
        if run_options is not None and run_options.model:
            model = run_options.model
        checks: list[tuple[str, Any, Callable[[Any], str], str]] = []
        if model is not None and model != "":
            checks.append(
                (
                    "model",
                    model if isinstance(model, str) else str(model),
                    engine_argv.check_model,
                    engine_argv.INVALID_MODEL_TEXT,
                )
            )
        if resume is not None and not resume.is_continue:
            checks.append(
                (
                    "resume",
                    resume.value,
                    self.check_resume_value,
                    engine_argv.INVALID_RESUME_TEXT,
                )
            )
        for field_name, value, check, text in checks:
            try:
                check(value)
            except engine_argv.EngineArgvError as exc:
                self.get_logger().warning(
                    "runner.argv.invalid_value",
                    engine=self.engine,
                    field=field_name,
                    reason=exc.reason,
                    preview=engine_argv.safe_preview(value),
                )
                # Never hand a bad id back as the run's resume token.
                return CompletedEvent(
                    engine=self.engine,
                    ok=False,
                    answer="",
                    resume=None,
                    error=text,
                    usage={PRESPAWN_BLOCKED_KEY: engine_argv.INVALID_ARGUMENT_BLOCK},
                )
        return None

    def _check_prespawn_ram_guard(
        self, resume: ResumeToken | None
    ) -> CompletedEvent | None:
        """Check host MemAvailable before spawning a new engine subprocess (#350).

        Returns `None` to allow the spawn (either above the warn threshold
        or disabled by config), or a `CompletedEvent(ok=False)` to block it.

        A non-blocking low-RAM state logs a `subprocess.prespawn.ram_warning`
        structured log entry so staging greps can surface "we were close to
        blocking" even when the spawn succeeded — deliberately does not emit
        a user-visible action event in this v1 because doing so would
        require threading an `EventFactory` through the guard, which
        complicates per-engine runners. A follow-up PR can add the
        user-visible warning once #347's telemetry wiring lands.
        """
        try:
            from .settings import load_settings_if_exists
            from .utils.proc_diag import mem_available_kb
        except ImportError:
            return None

        try:
            result = load_settings_if_exists()
        except Exception:  # noqa: BLE001 — config failures must NEVER block a run
            return None
        if result is None:
            return None
        settings, _ = result
        watchdog = settings.watchdog

        warn_mb = watchdog.prespawn_ram_warn_mb
        block_mb = watchdog.prespawn_ram_block_mb
        max_runs = getattr(watchdog, "max_concurrent_engine_runs", 0)
        per_run_reserve = getattr(watchdog, "prespawn_ram_per_run_reserve_mb", 0)
        if warn_mb <= 0 and block_mb <= 0 and max_runs <= 0:
            return None  # guard fully disabled

        logger = self.get_logger()

        # #589: concurrency ceiling. Checked before the RAM reading because it
        # is deterministic — on a small host the accumulating MCP-child leak
        # matters more than the instantaneous free-memory figure.
        from .utils.subprocess import live_engine_subprocess_count

        live_runs = live_engine_subprocess_count()
        # #838: idle live sessions (#776) stay inside manage_subprocess and so
        # count toward ``live_runs`` — on purpose (they still hold their MCP
        # children's RAM). Name them on the logs and the message so a block
        # while "nothing is running" explains itself, on any engine. #977:
        # counted per engine through the live-session seam.
        idle_by_engine = idle_live_session_counts()
        idle_live = sum(idle_by_engine.values())
        ctx: dict[str, Any] = {"idle_live_sessions": idle_live} if idle_live else {}
        idle_clause, advice = _guard_clauses(idle_by_engine, live_runs)
        if max_runs > 0 and live_runs >= max_runs:
            logger.error(
                "subprocess.prespawn.concurrency_blocked",
                engine=self.engine,
                live_runs=live_runs,
                max_runs=max_runs,
                **ctx,
            )
            return CompletedEvent(
                engine=self.engine,
                ok=False,
                answer="",
                resume=resume,
                error=(
                    f"🛑 Too many engine runs open on this host "
                    f"({live_runs}/{max_runs}{idle_clause}). {advice}"
                ),
                # #838: marks a guard block so the bridge never treats it as
                # a broken resume (it would clear the chat's saved session).
                usage={PRESPAWN_BLOCKED_KEY: "concurrency"},
            )

        avail_kb = mem_available_kb()
        if avail_kb is None:
            return None  # non-Linux / /proc unreadable — treat as ALLOW
        avail_mb = avail_kb // 1024

        # #589: raise the bar as concurrency rises. Without this, N chats each
        # pass a flat threshold independently and then collectively OOM the
        # host — the observed nsd failure mode.
        effective_block_mb = block_mb + per_run_reserve * live_runs

        if block_mb > 0 and avail_mb < effective_block_mb:
            # #1388: WARN — an expected guard decision, and the bridge's
            # RAM hold re-checks it every 15 s.
            logger.warning(
                "subprocess.prespawn.ram_blocked",
                engine=self.engine,
                avail_mb=avail_mb,
                block_mb=block_mb,
                effective_block_mb=effective_block_mb,
                live_runs=live_runs,
                per_run_reserve_mb=per_run_reserve,
                warn_mb=warn_mb,
                **ctx,
            )
            # #1195: live_runs is host-wide (every engine, every chat).
            runs = f"{live_runs} engine run(s) already open on this host{idle_clause}"
            if live_runs > 0 and effective_block_mb > block_mb:
                msg = (
                    f"🛑 Insufficient RAM to start engine ({avail_mb} MB free; "
                    f"need {effective_block_mb} MB with {runs}). {advice}"
                )
            else:
                msg = (
                    f"🛑 Insufficient RAM to start engine ({avail_mb} MB free, "
                    f"threshold {block_mb} MB{'; ' + runs if live_runs else ''}). "
                    f"{advice}"
                )
            return CompletedEvent(
                engine=self.engine,
                ok=False,
                answer="",
                resume=resume,
                error=msg,
                usage={PRESPAWN_BLOCKED_KEY: "ram"},
            )

        if warn_mb > 0 and avail_mb < warn_mb:
            logger.warning(
                "subprocess.prespawn.ram_warning",
                engine=self.engine,
                avail_mb=avail_mb,
                warn_mb=warn_mb,
                block_mb=block_mb,
                live_runs=live_runs,
                **ctx,
            )
        return None

    async def _subprocess_watchdog(
        self,
        proc: Any,
        stream: JsonlStreamState,
        reader_done: anyio.Event,
        logger: Any,
        pid: int,
    ) -> None:
        """Kill orphan children if stdout outlives the process.

        When a subprocess dies but child processes (e.g. MCP servers) inherit the
        stdout pipe FD, the JSONL reader blocks forever.  This watchdog polls for
        process death (``proc.wait()`` blocks until pipes drain, so we use
        ``os.kill(pid, 0)``), then after a grace period kills the process group
        to terminate orphan children and unblock the readers.

        Also detects liveness stalls: process alive but no stdout for
        ``_LIVENESS_TIMEOUT_SECONDS``.
        """
        import os as _os

        from .utils.proc_diag import collect_proc_diag, is_cpu_active

        liveness_warned = False
        prev_diag = None
        # #1313: a live runner's later turns re-arm the liveness check. Idle
        # is counted from the turn's start at the earliest, because a turn
        # can open on a written line before its first stdout frame.
        in_turn = True
        turn_armed_at = 0.0
        armed_turns: Any = None
        # #526 rc20 follow-up: pace ``subprocess.approval_pending`` INFO
        # so the watchdog emits at most once per 30 min while the user
        # deliberates. Tracked as a local rather than on the stream so
        # the lifetime matches the watchdog loop (per-subprocess).
        last_approval_pending_emit_at: float = 0.0
        last_background_wait_emit_at: float = 0.0

        # Poll until the process is dead or the reader finishes.
        while not reader_done.is_set():
            try:
                _os.kill(pid, 0)
            except (ProcessLookupError, PermissionError):
                break  # process exited

            # #494-B: collect a baseline diag on the first successful poll so
            # cpu_active has a real comparison snapshot if/when the liveness
            # watchdog fires. Without this prev_diag stayed None for the
            # lifetime of the run (`liveness_warned` latches one-shot, so the
            # post-warning assignment at the bottom never ran), and
            # is_cpu_active(None, diag) always returned None — which both
            # confused log readers and treated "unknown" as "definitely idle"
            # in the auto-kill check at `cpu_active is not True` below. After
            # this baseline, cpu_active becomes an accurate True/False; the
            # auto-kill semantics are now "kill only when CPU genuinely went
            # quiet during the 600s window".
            if prev_diag is None:
                prev_diag = collect_proc_diag(pid)

            was_in_turn, in_turn = in_turn, _turn_in_flight(stream)
            turns = getattr(stream.engine_state, "completed_turns", None)
            if (
                in_turn
                and stream.did_emit_completed
                and (not was_in_turn or turns != armed_turns)
            ):
                # #1313: a new live turn gets its own one-shot warning and a
                # fresh CPU baseline (the old one would show the previous
                # turn's work as activity and block the auto-kill). The turn
                # count also catches a close and reopen within one poll.
                armed_turns = turns
                liveness_warned = False
                turn_armed_at = time.monotonic()
                prev_diag = collect_proc_diag(pid)

            # Liveness stall detection
            if not liveness_warned and stream.last_stdout_at > 0 and in_turn:
                idle = time.monotonic() - max(stream.last_stdout_at, turn_armed_at)
                if idle >= self._LIVENESS_TIMEOUT_SECONDS:
                    # #526 rc20 follow-up: when the subprocess is awaiting a
                    # user approval on the control channel, emit a paced
                    # ``subprocess.approval_pending`` INFO instead of
                    # the ``subprocess.liveness_stall`` WARN. Skip the
                    # auto-kill branch entirely (approval-waiting is
                    # by definition not a hang). Without latching
                    # ``liveness_warned`` so a later genuine hang
                    # (post-approval) can still fire the WARN.
                    if _approval_pending(stream, logger):
                        now = time.monotonic()
                        if (
                            last_approval_pending_emit_at == 0.0
                            or now - last_approval_pending_emit_at
                            >= _APPROVAL_PENDING_REFIRE_S
                        ):
                            last_approval_pending_emit_at = now
                            diag = collect_proc_diag(pid)
                            cpu_active = is_cpu_active(prev_diag, diag)
                            recent = list(stream.recent_events)[-5:]
                            logger.info(
                                "subprocess.approval_pending",
                                pid=pid,
                                idle_seconds=round(idle, 1),
                                event_count=stream.event_count,
                                last_event_type=stream.last_event_type,
                                cpu_active=cpu_active,
                                recent_events=[(round(t, 1), lbl) for t, lbl in recent],
                                approval_pending=True,
                                source="watchdog",
                            )
                            prev_diag = diag
                    elif background := _background_pending(stream, logger):
                        # #975: agy is holding its answer for a background
                        # task. Same shape as the approval wait above: a
                        # paced INFO, no auto-kill, ``liveness_warned`` not
                        # latched so a real hang afterwards still warns.
                        now = time.monotonic()
                        if (
                            last_background_wait_emit_at == 0.0
                            or now - last_background_wait_emit_at
                            >= _APPROVAL_PENDING_REFIRE_S
                        ):
                            last_background_wait_emit_at = now
                            logger.info(
                                "subprocess.background_wait",
                                pid=pid,
                                idle_seconds=round(idle, 1),
                                background=background,
                                event_count=stream.event_count,
                                last_event_type=stream.last_event_type,
                                source="watchdog",
                            )
                    else:
                        liveness_warned = True
                        stream.liveness_stalls += 1
                        diag = collect_proc_diag(pid)
                        cpu_active = is_cpu_active(prev_diag, diag)
                        recent = list(stream.recent_events)[-5:]
                        logger.warning(
                            "subprocess.liveness_stall",
                            pid=pid,
                            idle_seconds=round(idle, 1),
                            event_count=stream.event_count,
                            last_event_type=stream.last_event_type,
                            tcp_established=diag.tcp_established if diag else None,
                            rss_kb=diag.rss_kb if diag else None,
                            cpu_active=cpu_active,
                            recent_events=[(round(t, 1), lbl) for t, lbl in recent],
                            approval_pending=False,
                        )
                        # Auto-kill: config enabled + zero TCP + CPU NOT active
                        if (
                            self._stall_auto_kill
                            and diag is not None
                            and diag.tcp_established == 0
                            and diag.alive
                            and cpu_active is not True
                        ):
                            logger.warning(
                                "subprocess.liveness_kill",
                                pid=pid,
                                reason="zero_tcp_zero_cpu",
                            )
                            # #590: descendant-aware — bare killpg missed
                            # grandchildren in separate sessions/pgroups.
                            from .utils.subprocess import signal_pid_group

                            signal_pid_group(pid, signal.SIGKILL)
                        prev_diag = diag

            await anyio.sleep(self._WATCHDOG_POLL_SECONDS)
        if reader_done.is_set():
            return
        if not stream.did_emit_completed:
            # Process is dead but reader hasn't finished — wait grace period.
            with anyio.move_on_after(self._WATCHDOG_GRACE_SECONDS):
                await reader_done.wait()
            # #1746: all read already, so nothing holds the pipe: the consumer
            # is only slow to get to it.
            if reader_done.is_set() or stream.stdout_eof:
                return
        if not stream.did_emit_completed and not stream.stdout_paused:
            # Reader still blocked — pipes likely held open by orphan children.
            logger.warning(
                "subprocess.died_without_completion",
                pid=pid,
            )
            # Kill the process group to terminate orphan children holding pipes
            # open. manage_subprocess uses start_new_session=True, so the process
            # group matches the subprocess PID. #590: descendant-aware so pgroup
            # escapees holding the pipes are also terminated.
            from .utils.subprocess import signal_pid_group

            signal_pid_group(pid, signal.SIGKILL)
            logger.warning("subprocess.killed_orphan_group", pid=pid)
        # #1746: a slow consumer can reach the result only now, so wait for it.
        # With none, a child the kill missed (its own session) may hold stdout
        # for as long as it lives: give up once nothing has been read for a
        # while. Every line restarts that wait.
        died_at = time.monotonic()
        while not (stream.did_emit_completed or reader_done.is_set()):
            if (
                time.monotonic() - max(died_at, stream.last_stdout_at)
                >= self._DEAD_NO_RESULT_SECONDS
            ):
                break
            await anyio.sleep(self._WATCHDOG_POLL_SECONDS)
        if stream.did_emit_completed and not stream.followup_turns:
            return
        # #776 / #505: a live runner keeps reading after the result, so the old
        # "stop at the first result" protection no longer applies. Once the
        # process is gone, give the reader a short drain for the final lines,
        # then close our read end so a grandchild holding the inherited stdout
        # fd can't block it. A paused reader gets a full drain once it reads on.
        paused = True
        while paused:
            paused = stream.stdout_paused
            with anyio.move_on_after(self._POST_EXIT_DRAIN_SECONDS):
                await reader_done.wait()
            if reader_done.is_set() or stream.stdout_eof:
                return
            paused = paused or stream.stdout_paused
        stream.stdout_held_after_exit = True
        logger.warning("subprocess.stdout_held_after_exit", pid=pid)
        stdout = getattr(proc, "stdout", None)
        if stdout is not None:
            with contextlib.suppress(Exception):
                await stdout.aclose()

    async def run_impl(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        # #350 / #589 pre-spawn guard — refuse or warn when the host is
        # near-OOM or the concurrency ceiling is reached. First statement
        # (#838) so a blocked spawn costs nothing: no run state, no args,
        # no ``runner.start`` log. A BLOCK yields a CompletedEvent(ok=False)
        # and returns early without forking.
        block_result = self._check_prespawn_ram_guard(resume)
        if block_result is not None:
            yield block_result
            return
        # #1034: a model / resume value the CLI could read as a flag.
        refusal = self._invalid_argv_refusal(resume)
        if refusal is not None:
            yield refusal
            return

        await arrival_mode.check_start(self.engine)  # #1915
        # No await from here to the spawn: nothing can come in between.
        refusal = self._plan_not_approved_refusal(resume)
        if refusal is not None:
            yield refusal
            return

        # #1781: no CLI argument can hold a NUL, and it carries no meaning.
        prompt = prompt.replace("\0", "")
        state = self.new_state(prompt, resume)
        self.start_run(prompt, resume, state=state)

        tag = self.tag()
        logger = self.get_logger()
        cmd = [self.command(), *self.build_args(prompt, resume, state=state)]
        logged_args = self._logged_args(cmd[1:], prompt)
        payload = self.stdin_payload(prompt, resume, state=state)
        # #1120: after env() so agy's own gate-key handling runs first.
        env = apply_run_env(self.env(state=state), get_run_context())
        logger.info(
            "runner.start",
            engine=self.engine,
            resume=resume.value if resume else None,
            prompt_len=len(prompt),
            args=logged_args,
        )
        # #205: prompt content may carry credentials/PII; keep at DEBUG so it
        # only surfaces with explicit operator opt-in.
        logger.debug(
            "runner.start_prompt",
            engine=self.engine,
            prompt_preview=prompt[:100] + "…" if len(prompt) > 100 else prompt,
        )

        cwd = get_run_base_dir()

        async with manage_subprocess(
            cmd,
            reap_orphans=self._reap_orphans,
            # #558 (08 §2): a runner whose state collects descendant PIDs
            # (agy's background children) gets them swept at teardown.
            # ``None`` for everyone else — identical to before.
            orphan_pid_snapshot=getattr(state, "orphan_pid_snapshot", None),
            # Each collected PID's /proc start time, so the sweep refuses a
            # recycled PID (#590 hardening).
            orphan_pid_starttimes=getattr(state, "orphan_pid_starttimes", None),
            # #1062: a cancelled run never reaches the ``subprocess.exit``
            # line below, so the teardown logs the exit of the process it
            # stopped. (Claude's runner passes it on its own path, #1194.)
            log_teardown_exit=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=cwd,
        ) as proc:
            if proc.stdout is None or proc.stderr is None:
                logger.error(
                    "subprocess.create.failed",
                    engine=self.engine,
                    reason="missing stdout/stderr pipes",
                    pid=proc.pid,
                )
                raise RuntimeError(self.pipes_error_message())
            if payload is not None and proc.stdin is None:
                logger.error(
                    "subprocess.create.failed",
                    engine=self.engine,
                    reason="missing stdin pipe for payload",
                    pid=proc.pid,
                )
                raise RuntimeError(self.pipes_error_message())

            logger.info(
                "subprocess.spawn",
                cmd=cmd[0] if cmd else None,
                args=logged_args,
                pid=proc.pid,
            )

            # #510: create the stream before sending the payload and publish
            # pid + stream together, so nobody ever sees this spawn's pid
            # paired with a previous spawn's stream.
            stream = JsonlStreamState(expected_session=resume)
            if self._EXPOSE_ENGINE_STATE:
                stream.engine_state = state
            self.last_pid = proc.pid
            self.current_stream = stream
            publish_run_stream(stream, proc.pid)
            self.on_spawned(state=state, pid=proc.pid)

            await self._send_payload(
                proc, payload, logger=logger, resume=resume, state=state
            )

            reader_done = anyio.Event()
            stderr_drained = anyio.Event()

            async def drain() -> None:
                # #558 phase 03: only a runner that overrides
                # ``on_stderr_line`` gets a hooked drain; every other engine
                # keeps the exact four-argument call.
                if (
                    type(self).on_stderr_line
                    is not JsonlSubprocessRunner.on_stderr_line
                ):
                    await self._drain_stderr_hooked(
                        proc, state, logger, tag, stream.stderr_capture
                    )
                else:
                    await drain_stderr(proc.stderr, logger, tag, stream.stderr_capture)
                stderr_drained.set()

            async with anyio.create_task_group() as tg:
                tg.start_soon(drain)
                tg.start_soon(
                    self._subprocess_watchdog,
                    proc,
                    stream,
                    reader_done,
                    logger,
                    proc.pid,
                )
                # #962: close the reader in this task, before teardown, when
                # the run is closed at a yield (a cancel landing in the bridge,
                # #614): Codex app-server's reader sends turn/interrupt there.
                async with contextlib.aclosing(
                    self._iter_jsonl_events(
                        stdout=proc.stdout,
                        stream=stream,
                        state=state,
                        resume=resume,
                        logger=logger,
                        pid=proc.pid,
                    )
                ) as jsonl_events:
                    async for evt in jsonl_events:
                        yield evt
                reader_done.set()
                if not stream.did_emit_completed:
                    # #1781: a CLI that quit at once may have left its error
                    # unread; bounded, as a child can hold stderr open (#502).
                    with anyio.move_on_after(_STDERR_DRAIN_GRACE_S):
                        await stderr_drained.wait()
                # #502 — Close our read end of stderr so drain_stderr
                # exits even when a child (e.g. an MCP server) inherited
                # the stderr fd and is keeping it open. Without this the
                # task group blocks forever waiting on drain_stderr and
                # `proc.wait()` below is never reached.
                with contextlib.suppress(Exception):
                    await proc.stderr.aclose()

            rc = await proc.wait()
            stream.proc_returncode = rc
            log_process_exit(proc, rc, logger)
            if stream.did_emit_completed:
                return
            found_session = stream.found_session
            if rc != 0:
                events = self.process_error_events(
                    rc,
                    resume=resume,
                    found_session=found_session,
                    state=state,
                    stderr_lines=stream.stderr_capture or None,
                )
                for evt in events:
                    if isinstance(evt, CompletedEvent):
                        self._log_completed_event(
                            logger=logger,
                            pid=proc.pid,
                            event=evt,
                            source="process_error",
                        )
                    yield evt
                return

            events = self.stream_end_events(
                resume=resume,
                found_session=found_session,
                state=state,
                stderr_lines=stream.stderr_capture or None,
            )
            for evt in events:
                if isinstance(evt, CompletedEvent):
                    self._log_completed_event(
                        logger=logger,
                        pid=proc.pid,
                        event=evt,
                        source="stream_end",
                    )
                yield evt


class Runner(Protocol):
    engine: str

    def is_resume_line(self, line: str) -> bool: ...

    def format_resume(self, token: ResumeToken) -> str: ...

    def extract_resume(self, text: str | None) -> ResumeToken | None: ...

    def run(
        self,
        prompt: str,
        resume: ResumeToken | None,
    ) -> AsyncIterator[UntetherEvent]: ...
