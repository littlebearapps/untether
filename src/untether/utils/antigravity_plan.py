"""Plan first for Antigravity (#981, shape A: decision R3-4, 2026-10-12).

agy has a native plan mode (``--mode=plan``). Under Untether's no-shell
Workspace agent (``--agent=untether-workspace``) a plan turn writes one plan
artifact into the conversation's own folder (``brain/<conversation id>/``,
with a ``<name>.metadata.json`` sidecar saying ``"requestFeedback": true``)
and then **stops by itself** (agy 1.3.3: P-H3b 5/5 on 2026-10-12, repeated
on 2026-10-13). Approving is a resume of the same conversation with
``--mode=accept-edits`` (P-H3c 5/5); revising is a resume in ``--mode=plan``
with the user's text (probed 2026-10-13: the same file is rewritten and the
turn stops again). No hook gate, hold or bypass is involved.

What agy does **not** give Untether, and this module fills (custom — see
the native-vs-custom register in ``docs/reference/runners/antigravity/``):

- **"A plan is ready."** agy's ``result`` is the same as any turn's, and
  ``init.permission_mode`` is ``request-review`` for plan and accept-edits
  runs alike. The only stream signal is a DONE ``write_to_file`` step whose
  ``TargetFile`` is inside ``brain/<conversation id>/``, and the stream
  carries the path only, so the body and the sidecar are read from that one
  file after ``realpath`` containment (amends D28 for this file only).
- **Approve / Deny / Let's discuss.** A small in-memory store of pending
  plan cards (one per plan turn), bound to the chat it was posted in. It
  could move onto the engine-neutral approval registry (#960) later.

Codex's plan card on the app-server transport (#965, D4) reuses the store,
the card and the ``agy_plan`` callback with ``engine="codex"`` (its own
words in ``_ENGINE_TEXT``); Antigravity's output is unchanged.

Everything here is pure or touches only this module's state; the runner,
the bridge and the ``agy_plan`` callback backend call into it.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio

from ..logging import get_logger

if TYPE_CHECKING:
    from ..context import RunContext
    from ..model import ResumeToken

logger = get_logger(__name__)

# agy's ``--mode`` value for a plan turn (allow-listed in antigravity_argv).
PLAN_AGY_MODE = "plan"
# The prompt the Approve button resumes the conversation with (D25, P-H3c).
APPROVE_PROMPT = "The plan is approved. Implement it now."
# D30: in a plan run agy turns the prompt into ``/plan …``, and a slash
# command it handles itself inside stream-json input ends the run (rc 2).
# Plan runs can't pass ``--disable-slash-commands`` (C7: it turns
# ``--mode=plan`` into a no-op), so a ``/``-leading prompt gets this prefix.
SLASH_ESCAPE = "Task: "

CALLBACK_PREFIX = "agy_plan"
ACTIONS = ("approve", "deny", "discuss")

# The write tools agy uses for artifacts (and for project files).
# #1272: agy 1.5.x renamed them ``write_file`` / ``edit_file`` (path in
# ``Path``, not ``TargetFile``); both sets are accepted.
PLAN_WRITE_TOOLS = frozenset(
    {
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
        "write_file",
        "edit_file",
    }
)
# Artifacts agy writes that are never a plan (P-H3c: ``walkthrough.md`` after
# an approved run; ``task.md`` is agy's own checklist).
_NOT_PLANS = frozenset({"walkthrough.md", "task.md"})
_SIDECAR_SUFFIX = ".metadata.json"
_MAX_WRITES = 32
_MAX_PLAN_BYTES = 256 * 1024
_MAX_SIDECAR_BYTES = 16 * 1024
# The plan as shown in the final; a long final is split across messages. A
# plan that is cut here can't be approved.
PLAN_BODY_CHARS = 20_000
_TRUNCATED_NOTE = "\n\n…\n\n_(plan truncated — ask Antigravity for the rest)_"

PENDING_TTL_S = 24 * 3600.0
_PENDING_MAX = 256


def brain_root() -> Path:
    """agy's per-conversation artifact folders (``~/.gemini/antigravity-cli/
    brain``; agy 1.3.3 on lba-1). Derived from the home directory only —
    never from a path the stream named."""
    return Path.home() / ".gemini" / "antigravity-cli" / "brain"


def escape_slash(prompt: str) -> str:
    """D30: a plan run's prompt never starts with ``/``."""
    if prompt.lstrip().startswith("/"):
        return SLASH_ESCAPE + prompt
    return prompt


def note_plan_write(writes: list[str], tool_name: str, params: Any) -> None:
    """Remember a finished artifact-capable write's target file (the
    runner calls this for every DONE tool step of a plan run)."""
    if tool_name not in PLAN_WRITE_TOOLS or not isinstance(params, dict):
        return
    target = params.get("TargetFile") or params.get("Path")
    if not isinstance(target, str) or not target or len(writes) >= _MAX_WRITES:
        return
    writes.append(target)


@dataclass(frozen=True, slots=True)
class PlanArtifact:
    name: str  # file name inside the conversation's artifact folder
    body: str  # as shown (capped at PLAN_BODY_CHARS)
    summary: str | None
    truncated: bool
    digest: str = ""  # of the whole file, not only what is shown


def _conversation_dir(conversation_id: str) -> Path | None:
    from .antigravity_argv import AgyArgvError, check_conversation

    try:
        check_conversation(conversation_id)
    except AgyArgvError:
        return None
    try:
        return (brain_root() / conversation_id).resolve()
    except (OSError, RuntimeError):
        return None


def _read_bounded(path: Path, limit: int) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as fh:
            return fh.read(limit + 1)
    except OSError:
        return None


def _sidecar(path: Path) -> dict[str, Any] | None:
    raw = _read_bounded(path.with_name(path.name + _SIDECAR_SUFFIX), _MAX_SIDECAR_BYTES)
    if raw is None or len(raw) > _MAX_SIDECAR_BYTES:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _plan_path(root: Path, target: str) -> Path | None:
    """*target* when it is a plan-named ``.md`` directly inside *root*."""
    try:
        path = Path(os.path.expanduser(target)).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if path.parent != root or path.suffix != ".md" or path.name in _NOT_PLANS:
        return None
    return path


def touches_plan(conversation_id: str | None, tool_name: str, params: Any) -> bool:
    """#1299: whether this step (running or finished) writes a plan file of
    the conversation, so an older card's plan is no longer the current one."""
    writes: list[str] = []
    note_plan_write(writes, tool_name, params)
    root = _conversation_dir(conversation_id) if conversation_id and writes else None
    return root is not None and _plan_path(root, writes[0]) is not None


def find_plan(conversation_id: str | None, writes: list[str]) -> PlanArtifact | None:
    """The plan this turn wrote, newest write first, or None.

    A candidate must ``realpath`` to a ``.md`` file directly inside
    ``brain/<conversation id>/`` (a symlink out, ``..`` or another
    conversation's folder never counts), must not be ``walkthrough.md`` /
    ``task.md``, and its sidecar — when readable — must say
    ``requestFeedback: true``.
    """
    if not conversation_id or not writes:
        return None
    root = _conversation_dir(conversation_id)
    if root is None:
        return None
    seen: set[Path] = set()
    for target in reversed(writes):
        path = _plan_path(root, target)
        if path is None or path in seen:
            continue
        seen.add(path)
        name = path.name
        meta = _sidecar(path)
        if meta is not None and meta.get("requestFeedback") is not True:
            continue
        raw = _read_bounded(path, _MAX_PLAN_BYTES)
        if raw is None:
            logger.warning("antigravity.plan.unreadable", name=name)
            continue
        body = raw[:_MAX_PLAN_BYTES].decode("utf-8", errors="replace").strip()
        if not body:
            continue
        truncated = len(raw) > _MAX_PLAN_BYTES or len(body) > PLAN_BODY_CHARS
        if len(body) > PLAN_BODY_CHARS:
            body = body[:PLAN_BODY_CHARS].rstrip()
        summary = meta.get("summary") if meta is not None else None
        if meta is None:
            logger.info("antigravity.plan.sidecar_missing", name=name)
        return PlanArtifact(
            name=name,
            body=body,
            summary=summary if isinstance(summary, str) and summary else None,
            truncated=truncated,
            digest=_digest(raw),
        )
    return None


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


# ── what the plan turn's final says ────────────────────────────────────────


def plan_answer(plan: PlanArtifact, response: str) -> str:
    """The plan turn's final: the plan itself, then agy's own reply."""
    body = plan.body + (_TRUNCATED_NOTE if plan.truncated else "")
    parts = [f"📋 **Plan** — `{plan.name}`", body]
    if response.strip():
        parts.extend(["---", response.strip()])
    return "\n\n".join(parts)


NO_PLAN_NOTE = (
    "ℹ️ Plan first: no plan was written this time, so there is nothing to "
    "approve yet. Reply to keep planning, or pick Workspace in /config to let "
    "Antigravity make changes."
)

# #1299: the same, while the conversation's earlier card can still be approved.
PLAN_KEPT_NOTE = (
    "ℹ️ Plan first: no new plan was written this time, so the earlier plan "
    "still stands. Approve it on its card, or reply to keep planning."
)


def approved_header(name: str) -> str:
    return f"📋 Plan (approved) — `{name}`"


# #835: an unattended Plan first run posts its plan and changes nothing.
UNATTENDED_DENIED_LABEL = "plan approval"


# The unattended hint's words per engine: config section, mode, mode label.
_HINT_WORDS = {
    "antigravity": ("[antigravity]", "workspace", "Workspace"),
    "codex": ("[engines.codex]", "auto", "Full auto"),  # #965
}


def unattended_hint(
    trigger: str, source: str | None = None, *, engine: str = "antigravity"
) -> str:
    """The 🔒 footer's remedy for an unattended Plan first run. *source* is
    where the mode came from (#1159, ``permission_mode_source``)."""
    section, mode, label = _HINT_WORDS.get(engine, _HINT_WORDS["antigravity"])
    if trigger.startswith("webhook:"):
        fix = f"pick {label} in /config for webhook runs that should make changes"
        if source == "chat":
            return f"this webhook uses this chat's permission mode \N{EM DASH} {fix}"
        if source == "engine_config":
            return (
                f"this webhook uses {section} permission_mode in untether.toml "
                f'(this chat has none set) \N{EM DASH} set it to "{mode}" '
                f"there, or {fix}"
            )
        if source == "trigger":
            return (
                "this webhook sets its own permission_mode \N{EM DASH} set it to "
                f'"{mode}" on the webhook to let it make changes'
            )
        if source == "strict_defaults":  # #1701
            return (
                '[triggers] webhook_defaults = "strict" chose this webhook\'s '
                f'mode \N{EM DASH} set engine and permission_mode = "{mode}" on '
                'the webhook to let it make changes (Codex\'s "auto" also needs '
                "allow_unsafe_permission_mode = true)"
            )
        return (
            f"webhooks use the chat's /planmode, else {section} "
            f"permission_mode in untether.toml \N{EM DASH} {fix}"
        )
    return (
        f'set permission_mode = "{mode}" on the cron to let it make the '
        "change, or approve plans from the chat"
    )


# ── the card ───────────────────────────────────────────────────────────────

APPROVE_LABEL = "✅ Approve Plan"  # Claude's label (#383)
DENY_LABEL = "❌ Deny"
DISCUSS_LABEL = "💬 Let's discuss"

CARD_CAPTION = (
    "Approving lets Antigravity carry out this plan in Workspace mode: it "
    "edits files in this project and has no shell. Deny changes nothing. "
    "Let's discuss: reply with what to change and it revises the plan."
)


def callback_data(action: str, request_id: str) -> str:
    return f"{CALLBACK_PREFIX}:{action}:{request_id}"


def keyboard(
    request_id: str, *, engine: str = "antigravity", approve: bool = True
) -> list[list[dict[str, str]]]:
    approve_button = {
        "text": APPROVE_LABEL,
        "callback_data": callback_data("approve", request_id),
    }
    return [
        [
            *([approve_button] if approve else []),
            {"text": DENY_LABEL, "callback_data": callback_data("deny", request_id)},
        ],
        [
            {
                "text": _text(engine).discuss_label,
                "callback_data": callback_data("discuss", request_id),
            }
        ],
    ]


TOO_LONG_CAPTION = (
    "This plan is too long to show in full, so it can't be approved here. Deny "
    "changes nothing. Let's discuss: ask for a shorter plan."
)
INCOMPLETE_CAPTION = (
    "Part of this plan couldn't be sent, so it can't be approved here. Send a "
    "message asking to see it again."
)

_STATUS_TEXT = {
    "approve": "✅ Plan approved — Antigravity is carrying it out (Workspace).",
    "deny": (
        "❌ Plan denied — nothing was changed. Send a message to keep "
        "planning, or /new to start over."
    ),
    "discuss": (
        "💬 Let's discuss — reply with what to change and Antigravity will "
        "revise the plan."
    ),
    # #1074: a newer plan turn on the conversation replaced this card.
    "superseded": "ℹ️ Replaced by a newer plan — use the latest card.",
    # #1474: a run without plan mode, or /new, moved on from this plan.
    "closed": "ℹ️ No longer current — it can't be approved any more.",
    # #1822: the conversation moved on before the approved run could start.
    "outdated": "⚠️ Approved, but not carried out — nothing was changed.",
}


# #965 (D4): Codex's plan card reuses this store and callback.
CODEX_APPROVE_PROMPT = "Implement the plan."
CODEX_CARD_CAPTION = (
    "Approving lets Codex carry out this plan in Ask me mode: it edits files "
    "in this project and asks before anything more. Deny changes nothing. "
    "Keep planning: reply with what to change and it revises the plan."
)
_CODEX_STATUS_TEXT = {
    "approve": "✅ Plan approved — Codex is carrying it out (Ask me).",
    # plan-auto: posted already approved, the implement run queued.
    "approve_auto": "✅ Plan approved (auto) — Codex is carrying it out (Ask me).",
    "deny": _STATUS_TEXT["deny"],
    "discuss": (
        "💬 Keep planning — reply with what to change and Codex will revise the plan."
    ),
    "superseded": _STATUS_TEXT["superseded"],
    "closed": _STATUS_TEXT["closed"],
    "outdated": _STATUS_TEXT["outdated"],
}

# #1874, #1962: the chat is in a stricter mode by now than the plan would run in.
STRICTER_MODE = (
    "⏸️ Not carried out — this chat is now in {}. To go ahead, pick another mode in "
    "/config, then send a message."
)
STRICTER_TOAST = "Not carried out: this chat is now in {}"
# The change was still being saved when the wait for it ran out.
MODE_NOT_SETTLED = (
    "⏸️ Not carried out — this chat's mode is being changed right now. Send a message "
    "to go on."
)

# #1874: the line on the card of a plan-auto plan that wasn't approved by itself.
NOT_AUTO_ANY_MORE = (
    "This chat is no longer in Plan first (auto), so this plan waits for you."
)
MODE_BEING_CHANGED = (  # #1916
    "The permission mode was being changed just then, so this plan waits for you."
)
NEWER_MESSAGE_FIRST = "You sent a newer message, so this plan waits for you."
LAST_MESSAGE_UNREAD = (
    "Codex finished this plan without reading your last message, so it waits for you."
)


@dataclass(frozen=True, slots=True)
class _EngineText:
    head: str
    caption: str
    status: dict[str, str]
    discuss_label: str
    discuss_toast: str
    approve_prompt: str
    approve_mode: str  # the approved run's permission mode
    name: str


_ENGINE_TEXT = {
    "antigravity": _EngineText(
        "📋 Antigravity's plan is ready",
        CARD_CAPTION,
        _STATUS_TEXT,
        DISCUSS_LABEL,
        "Let's discuss…",
        APPROVE_PROMPT,
        "workspace",
        "Antigravity",
    ),
    "codex": _EngineText(
        "📋 Codex's plan is ready",
        CODEX_CARD_CAPTION,
        _CODEX_STATUS_TEXT,
        "💬 Keep planning",
        "Keep planning…",
        CODEX_APPROVE_PROMPT,
        "ask",  # D2: Ask me
        "Codex",
    ),
}


def _text(engine: str) -> _EngineText:
    return _ENGINE_TEXT.get(engine, _ENGINE_TEXT["antigravity"])


def approve_prompt(engine: str) -> str:
    return _text(engine).approve_prompt


def approve_mode(engine: str) -> str:
    return _text(engine).approve_mode


def engine_name(engine: str) -> str:
    return _text(engine).name


def discuss_toast(engine: str) -> str:
    return _text(engine).discuss_toast


def card_text(
    name: str,
    decision: str | None = None,
    *,
    engine: str = "antigravity",
    cut: bool = False,
) -> str:
    text = _text(engine)
    head = f"{text.head} — {name}"
    if decision is None:
        return f"{head}\n\n{TOO_LONG_CAPTION if cut else text.caption}"
    return f"{head}\n\n{text.status.get(decision, decision)}"


# #1688: Codex's ``request_user_input_async`` question card shares this store
# and callback (``agy_plan:a<i>:<request id>``). Codex doesn't wait for it:
# a tap resumes the thread with the option as the next user message, the
# tool's own contract ("any reply arrives … as a new user message").
ANSWER = "answer"
QUESTION_MAX_OPTIONS = 4
_QUESTION_TITLE_CHARS = 1000
QUESTION_CAPTION = (
    "Tap an answer to send it to Codex, or reply in this chat in your own words."
)
_QUESTION_STATUS = {
    "superseded": "ℹ️ No longer current — Codex has moved on.",
    "closed": "ℹ️ No longer current — Codex has moved on.",
    # The cwd check refused the tap (the chat's project moved).
    "deny": "⚠️ Not sent — this chat's project changed. Reply in the chat instead.",
}
QUESTION_EXPIRED_TEXT = (
    "⚠️ This question has expired (or Untether restarted) — reply in this "
    "chat to answer Codex."
)


def answer_action(index: int) -> str:
    return f"a{index}"


def answer_index(action: str) -> int | None:
    """The option index of an ``a<i>`` tap, else None."""
    if len(action) == 2 and action[0] == "a" and action[1].isdigit():
        return int(action[1])
    return None


def question_keyboard(
    request_id: str, options: list[str]
) -> list[list[dict[str, str]]]:
    return [
        [
            {
                "text": option if len(option) <= 60 else f"{option[:59]}…",
                "callback_data": callback_data(answer_action(i), request_id),
            }
        ]
        for i, option in enumerate(options)
    ]


def plan_card_text(plan: PendingPlan, decision: str | None = None) -> str:
    """A card's text: a question card's (#1688) or ``card_text``."""
    options = plan.extra.get("options")
    if options is None:
        if decision == "outdated":
            decision = plan.extra.get("refused", decision)  # #1962
        return card_text(plan.name, decision, engine=plan.engine)
    head = f"❓ Codex asked — {plan.name[:_QUESTION_TITLE_CHARS]}"
    if decision is None:
        if more := plan.extra.get("more_options"):
            # #1712: the final above the card lists every option.
            head += f"\n\n+{more} more in the message above: type your answer."
        return f"{head}\n\n{QUESTION_CAPTION}"
    if decision == ANSWER:
        return f"{head}\n\n✅ Sent to Codex: {plan.extra.get('answer', '')}"
    return f"{head}\n\n{_QUESTION_STATUS.get(decision, decision)}"


# ── pending plan cards ──────────────────────────────────────────────────────


@dataclass(slots=True)
class PendingPlan:
    request_id: str
    conversation_id: str
    channel_id: int | None
    thread_id: int | None
    context: RunContext | None
    cwd: str | None
    originator: int | None
    name: str
    created_at: float
    status: str = "pending"  # pending | claimed | approve | deny | discuss | superseded
    claim_owner: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    engine: str = "antigravity"  # #965: "codex" too
    # #1822: hash of agy's plan file as shown ("" for Codex, whose plan can
    # only change through a turn).
    digest: str = ""


_LOCK = threading.Lock()
_PENDING: dict[str, PendingPlan] = {}
# conversation id → the plan whose Approve is waiting for its resumed run.
# #1822: dropped by any other turn or a newer plan, so its run won't start.
_APPROVED: dict[str, PendingPlan] = {}
# #1299: Antigravity conversations with a plan turn running now. Their open
# cards can't be answered until it ends: an Approve would wait behind the turn
# and then carry out whatever plan it wrote.
_PLANNING: set[str] = set()
# #1822: queued messages whose run is starting (pre-launch checks), as
# ``(engine, conversation id, channel id, topic)``; the id is "" for a
# ``/continue``, which holds its own topic only.
_STARTING: list[tuple[str, str, int | None, int | None]] = []
# #1822: whether a message that arrived in the card's chat, or is queued for
# its conversation, hasn't started yet (installed by the Telegram loop).
_MESSAGE_WAITING: Callable[[PendingPlan], bool] | None = None
# #1922: whether one has its place in the conversation's queue already.
_QUEUED: Callable[[ResumeToken], bool] | None = None


def _now() -> float:
    return time.monotonic()


def _sweep(now: float) -> None:
    for rid in [r for r, p in _PENDING.items() if now - p.created_at > PENDING_TTL_S]:
        _PENDING.pop(rid, None)
    for cid in [c for c, p in _APPROVED.items() if now - p.created_at > PENDING_TTL_S]:
        _APPROVED.pop(cid, None)
    while len(_PENDING) > _PENDING_MAX:
        _PENDING.pop(next(iter(_PENDING)))


def register(
    *,
    conversation_id: str,
    name: str,
    channel_id: int | None,
    thread_id: int | None,
    context: RunContext | None,
    cwd: str | None,
    originator: int | None,
    engine: str = "antigravity",
    digest: str = "",
) -> PendingPlan:
    """A new plan card; earlier pending cards of the conversation are
    superseded (only the newest plan can be approved)."""
    now = _now()
    if context is not None:
        context = replace(context, approved_plan=None)
    with _LOCK:
        _sweep(now)
        _APPROVED.pop(conversation_id, None)
        superseded = _supersede_locked(lambda p: p.conversation_id == conversation_id)
        rid = secrets.token_hex(6)
        while rid in _PENDING:
            rid = secrets.token_hex(6)
        plan = PendingPlan(
            request_id=rid,
            conversation_id=conversation_id,
            channel_id=channel_id,
            thread_id=thread_id,
            context=context,
            cwd=cwd,
            originator=originator,
            name=name,
            created_at=now,
            engine=engine,
            digest=digest,
        )
        if superseded:
            plan.extra["superseded"] = superseded
        _PENDING[rid] = plan
    return plan


def _supersede_locked(match: Callable[[PendingPlan], bool]) -> list[str]:
    retired: list[str] = []
    for plan in _PENDING.values():
        if plan.status in ("pending", "discuss") and match(plan):
            plan.status = "superseded"
            retired.append(plan.request_id)
    return retired


def supersede(conversation_id: str) -> list[str]:
    """Older cards of this conversation can't be approved any more (their
    plan is being rewritten, or plan mode is off: #1474). Returns their ids."""
    with _LOCK:
        return _supersede_locked(lambda p: p.conversation_id == conversation_id)


def turn_started(conversation_id: str, *, hold: bool = False) -> list[str]:
    """#1822: a turn starts on the conversation, whatever its mode. Its open
    cards can't be approved any more (their ids are returned), and an approval
    whose run hasn't started doesn't stand. ``hold`` (#1299, an Antigravity
    plan turn): the open cards are only held, see :func:`plan_turn_ended`."""
    from .paths import get_run_channel_id, get_run_thread_id

    channel_id, thread_id = get_run_channel_id(), get_run_thread_id()
    with _LOCK:
        _STARTING[:] = [
            s
            for s in _STARTING
            if s[1] != conversation_id
            and (s[1] or not _same_topic(s[2:], channel_id, thread_id))
        ]
        _APPROVED.pop(conversation_id, None)
        for plan in _PENDING.values():
            if plan.conversation_id == conversation_id and plan.status == "claimed":
                # Its Approve is on its way; or its claim is released again.
                plan.extra["outdated"] = "held" if hold else "superseded"
        if hold:
            _PLANNING.add(conversation_id)
            return []
        retired = _supersede_locked(lambda p: p.conversation_id == conversation_id)
        for rid in retired:
            _PENDING[rid].extra["moved_on"] = True  # no newer plan yet
        return retired


@contextlib.contextmanager
def run_starting(
    token: ResumeToken, channel_id: int | None, thread_id: int | None = None
) -> Iterator[None]:
    """#1822: hold the conversation's cards from here until the run's turn
    starts (:func:`turn_started`), or it ends without one (refused)."""
    conversation_id = "" if token.is_continue else token.value
    entry = (token.engine, conversation_id, channel_id, thread_id)
    with _LOCK:
        _STARTING.append(entry)
    try:
        yield
    finally:
        with _LOCK, contextlib.suppress(ValueError):
            _STARTING.remove(entry)


def install_message_waiting(
    fn: Callable[[PendingPlan], bool] | None,
    queued: Callable[[ResumeToken], bool] | None = None,
) -> None:
    global _MESSAGE_WAITING, _QUEUED
    _MESSAGE_WAITING, _QUEUED = fn, queued


def _starting_locked(plan: PendingPlan) -> bool:
    return any(
        engine == plan.engine
        and (
            cid == plan.conversation_id
            if cid
            else _same_topic(where, plan.channel_id, plan.thread_id)
        )
        for engine, cid, *where in _STARTING
    )


def _same_topic(
    where: Sequence[int | None], channel_id: int | None, thread_id: int | None
) -> bool:
    from ..live_sessions import topic_filter

    if channel_id is None or where[0] != channel_id:
        return where[0] == channel_id
    in_topic = topic_filter(channel_id, thread_id)
    return in_topic is None or in_topic(where[1])


def answer_overtaken(plan: PendingPlan) -> bool:
    """#1922: since this question's answer was tapped, a turn began or is
    starting on the conversation, or a message was queued for it: the answer
    would run behind it."""
    from ..model import ResumeToken

    token = ResumeToken(engine=plan.engine, value=plan.conversation_id)
    with _LOCK:
        return (
            "outdated" in plan.extra
            or _starting_locked(plan)
            or (_QUEUED is not None and _QUEUED(token))
        )


def card_is_over(request_id: str, channel_id: int | None) -> bool:
    """No tap on it can do anything any more."""
    plan = peek(request_id, channel_id)
    return plan is None or plan.status not in ("pending", "discuss", "claimed")


def _on_hold_locked(plan: PendingPlan) -> bool:
    return (
        plan.conversation_id in _PLANNING
        or _starting_locked(plan)
        or (_MESSAGE_WAITING is not None and _MESSAGE_WAITING(plan))
    )


def plan_turn_ended(conversation_id: str) -> None:
    """#1299: lift the hold; a card the turn didn't replace works again. One
    it did, on a run that ended without telling the bridge (/cancel), reads
    ``closed``: no newer card exists."""
    with _LOCK:
        _PLANNING.discard(conversation_id)
        for plan in _PENDING.values():
            if plan.conversation_id == conversation_id and plan.status == "superseded":
                plan.extra["moved_on"] = True


def on_hold(plan: PendingPlan) -> bool:
    """A newer message comes first, so the card can't be answered now."""
    with _LOCK:
        return _on_hold_locked(plan)


def has_open_card(conversation_id: str | None) -> bool:
    """A card still showing its buttons (Let's discuss took them off)."""
    with _LOCK:
        _sweep(_now())
        return any(
            p.conversation_id == conversation_id and p.status == "pending"
            for p in _PENDING.values()
        )


def _withdraw_locked(match: Callable[[PendingPlan], bool]) -> list[PendingPlan]:
    """Approved plans whose run hasn't started: it won't."""
    dropped = [p for p in _APPROVED.values() if match(p)]
    for plan in dropped:
        _APPROVED.pop(plan.conversation_id)
        plan.status = "outdated"
    return dropped


def cancel_approved(
    match: Callable[[PendingPlan], bool], starting: str | None = None
) -> list[str]:
    """#1881: ``/cancel`` after a plan was approved (by a tap or by itself) and
    before its run has started. Returns the ids of the cards to close; the run
    drops itself without a message. ``starting`` (#1889): the plan of a run that
    is being stopped before its engine has reported a session."""
    with _LOCK:
        _sweep(_now())
        plan = _PENDING.get(starting) if starting is not None else None
        dropped = _withdraw_locked(lambda p: p is plan or match(p))
        if plan is not None and plan.status == "approve":  # taken at the spawn
            plan.status = "outdated"
            dropped.append(plan)
        dropped += [
            plan  # its Approve is on its way
            for plan in _PENDING.values()
            if plan.status == "claimed" and "options" not in plan.extra and match(plan)
        ]
        for plan in dropped:
            plan.extra["cancelled"] = True
        return [plan.request_id for plan in dropped]


def supersede_chat(
    channel_id: int, thread_filter: Callable[[int | None], bool] | None
) -> list[str]:
    """#1474: ``/new`` here, so no open card in the chat can be approved
    (``thread_filter``: only that topic's cards, ``/new``'s own scope)."""

    def here(plan: PendingPlan) -> bool:
        return plan.channel_id == channel_id and (
            thread_filter is None or thread_filter(plan.thread_id)
        )

    with _LOCK:
        dropped = _withdraw_locked(here)
        for plan in _PENDING.values():
            if plan.status == "claimed" and here(plan):
                plan.extra["outdated"] = "superseded"  # its Approve is on its way
        return [p.request_id for p in dropped] + _supersede_locked(here)


def retire(
    request_ids: list[str], decision: str = "superseded"
) -> list[dict[str, str]]:
    """#1074: ``{"id", "text"}`` for each superseded card still showing its
    buttons, for the bridge to edit (``runner.RETIRED_CARDS_KEY``). Each card
    is handed out once; a tap on it retires it too (``mark_retired``).
    #1474: ``closed`` when no newer plan replaced it. An approved plan whose
    run was dropped says so."""
    out: list[dict[str, str]] = []
    with _LOCK:
        for rid in request_ids:
            plan = _PENDING.get(rid)
            if plan is None or plan.status not in ("superseded", "outdated"):
                continue
            if plan.extra.get("retired"):
                continue
            plan.extra["retired"] = decision  # #1506: a tap's toast matches
            shown = "outdated" if plan.status == "outdated" else decision
            out.append({"id": rid, "text": plan_card_text(plan, shown)})
    return out


def dead_cards(conversations: Iterable[str | None]) -> list[str]:
    """#1925: cards that can't be approved any more and still show their buttons.
    A finished run hands its own out (:func:`retire`); a cancelled one doesn't."""
    wanted = {*conversations} - {None, ""}
    with _LOCK:
        return [
            plan.request_id
            for plan in _PENDING.values()
            if plan.conversation_id in wanted
            and plan.status == "superseded"
            and not plan.extra.get("retired")
        ]


def superseded_reason(plan: PendingPlan) -> str:
    """#1506: ``closed`` for a card ``/new`` (or a non-plan run, also while it
    still runs) closed, else ``superseded`` (a newer plan replaced it)."""
    retired = plan.extra.get("retired", "closed" if "moved_on" in plan.extra else None)
    return "closed" if retired == "closed" else "superseded"


def mark_retired(request_id: str) -> None:
    with _LOCK:
        plan = _PENDING.get(request_id)
        if plan is not None:
            plan.extra["retired"] = True


def originator(request_id: str) -> int | None:
    with _LOCK:
        plan = _PENDING.get(request_id)
        return plan.originator if plan is not None else None


def _visible(plan: PendingPlan | None, channel_id: int | None) -> PendingPlan | None:
    # #388 / #715 parity: a card only answers in the chat it was posted in.
    if plan is None:
        return None
    if (
        channel_id is not None
        and plan.channel_id is not None
        and plan.channel_id != channel_id
    ):
        return None
    return plan


def peek(request_id: str, channel_id: int | None) -> PendingPlan | None:
    with _LOCK:
        return _visible(_PENDING.get(request_id), channel_id)


def claim(
    request_id: str, channel_id: int | None, owner: str
) -> tuple[str, PendingPlan | None]:
    """``("ok", plan)`` when *owner* now holds the card (or already did),
    else ``(reason, plan_or_None)`` with reason ``expired`` / ``claimed`` /
    ``superseded`` / ``planning`` / ``answered``. Synchronous: two taps can't both win."""
    with _LOCK:
        _sweep(_now())
        plan = _visible(_PENDING.get(request_id), channel_id)
        if plan is None:
            return "expired", None
        if plan.status == "claimed":
            return ("ok", plan) if plan.claim_owner == owner else ("claimed", plan)
        if plan.status == "superseded":
            return superseded_reason(plan), plan
        if plan.status in ("pending", "discuss"):
            if _on_hold_locked(plan):
                return "planning", plan
            plan.extra["prior_status"] = plan.status
            plan.extra.pop("outdated", None)
            plan.extra.pop("cancelled", None)
            plan.status = "claimed"
            plan.claim_owner = owner
            return "ok", plan
        return "answered", plan


def release(owner: str) -> None:
    """Undo a claim *owner* still holds (its handler failed or never ran)."""
    with _LOCK:
        for plan in _PENDING.values():
            if plan.status == "claimed" and plan.claim_owner == owner:
                prior = plan.extra.pop("prior_status", "pending")
                gone = plan.extra.get("outdated") == "superseded"
                plan.status = "superseded" if gone else prior
                plan.claim_owner = None


def resolve(
    request_id: str, decision: str, *, tapped_by: int | None = None
) -> PendingPlan | None:
    """Record the decision; ``approve`` also arms the one-shot marker the
    resumed run picks up (its footer and ``📋 Plan (approved)`` header).
    ``discuss`` leaves the card answerable (the user may still approve)."""
    with _LOCK:
        plan = _PENDING.get(request_id)
        if plan is None:
            return None
        plan.status = decision
        plan.claim_owner = None
        plan.extra.pop("prior_status", None)
        discussed = decision == "discuss"
        if discussed and plan.extra.get("outdated") == "superseded":
            # /new (or a turn) came after the tap: nothing left to discuss.
            plan.status, discussed = "superseded", False
            plan.extra["moved_on"] = True
        plan.extra["discussed_by"] = tapped_by if discussed else None
        plan.extra["discussed_at"] = _now()
        if decision == "approve" and plan.extra.get("cancelled"):
            plan.status = "outdated"
        elif decision == "approve" and not plan.extra.get("outdated"):
            _APPROVED[plan.conversation_id] = plan
        return plan


def approval_stands(request_id: str) -> bool:
    """#1822: the plan the approved run would carry out is still the one that
    was approved: no turn and no newer plan on the conversation since, and
    (agy, which reads it from its file) the same text."""
    with _LOCK:
        _sweep(_now())
        plan = next((p for p in _APPROVED.values() if p.request_id == request_id), None)
    if plan is None or not plan.digest:
        return plan is not None
    root = _conversation_dir(plan.conversation_id)
    raw = _read_bounded(root / plan.name, _MAX_PLAN_BYTES) if root else None
    return raw is not None and _digest(raw) == plan.digest


def approved_by_itself(request_id: str | None) -> bool:
    """plan-auto: nobody tapped Approve."""
    with _LOCK:
        plan = _PENDING.get(request_id or "")
        return plan is not None and "auto" in plan.extra


def note_message(chat_id: int, in_topic: Callable[[int | None], bool]) -> None:
    """#1925: a message is in line. Whatever becomes of it (it may be refused:
    a busy ``/continue``), a plan that approved itself waits for a person now."""
    with _LOCK:
        for plan in _APPROVED.values():
            if plan.channel_id == chat_id and in_topic(plan.thread_id):
                plan.extra["newer_message"] = True


def _overtaken_locked(plan: PendingPlan) -> bool:
    """#1925: a plan that approved itself, and a message sent since."""
    return "auto" in plan.extra and (
        "newer_message" in plan.extra
        or (_MESSAGE_WAITING is not None and _MESSAGE_WAITING(plan))
    )


def overtaken(request_id: str) -> bool:
    """#1925: asked as the approved run starts. Its own job, which
    :func:`on_hold` would find, is no message."""
    with _LOCK:
        plan = _PENDING.get(request_id)
        return plan is not None and _overtaken_locked(plan)


def take_back(request_id: str) -> PendingPlan | None:
    """#1925: the plan's card can be answered again; None if it isn't approved
    any more."""
    with _LOCK:
        plan = _PENDING.get(request_id)
        if plan is None or _APPROVED.get(plan.conversation_id) is not plan:
            return None
        _APPROVED.pop(plan.conversation_id)
        plan.status = "pending"
        plan.extra.pop("auto", None)
        plan.extra.pop("newer_message", None)
        return plan


# #1881: the approved run reached its start, but the approval was gone.
WITHDRAWN_BLOCK = "plan_withdrawn"
WITHDRAWN_TEXT = (
    "⚠️ The plan wasn't carried out, and nothing was changed: its approval was "
    "withdrawn, or this chat is in a stricter mode now. Send a message to go on."
)
OVERTAKEN_TEXT = (  # #1925
    "⚠️ The plan wasn't carried out, and nothing was changed: you sent a newer "
    "message, which comes first."
)


def carry_out(request_id: str) -> bool:
    """#1881: whether the approved run may reach the engine now. Asked right
    before it does; a retry of the same run may too."""
    from ..arrival_mode import plan_auto_overruled

    with _LOCK:
        plan = _PENDING.get(request_id)
    if plan is None or plan.status != "approve":
        return False
    if "started" in plan.extra:
        return True
    if (
        not approval_stands(request_id)
        or overtaken(request_id)
        or (
            "auto" in plan.extra
            and plan_auto_overruled(plan.engine, approved=True) is not None
        )
    ):
        return False
    plan.extra["started"] = True
    return True


def keep_for_retry(request_id: str) -> None:
    """The daily budget refused the approved run, and **Run anyway** can still
    start it: the next :func:`run_over` is that refusal's. The approval is older
    than the button, so it doesn't outlive it (``PENDING_TTL_S``)."""
    with _LOCK:
        plan = _PENDING.get(request_id)
        if plan is not None:
            plan.extra["retry"] = True


def run_over(request_id: str) -> list[str]:
    """The approved run has ended, or won't come: its approval goes with it, or
    a later ``/cancel`` would find it. Returns the card to close when the engine
    was never reached."""
    with _LOCK:
        plan = _PENDING.get(request_id)
        if plan is not None and plan.extra.pop("retry", False):
            return []
        if plan is None or _APPROVED.get(plan.conversation_id) is not plan:
            return []
        _APPROVED.pop(plan.conversation_id)
        if "started" in plan.extra:
            return []
        plan.status = "outdated"
        return [request_id]


def drop_approval(request_id: str) -> tuple[PendingPlan | None, PendingPlan | None]:
    """The refused plan (its card now reads ``outdated``) and the open card of
    the conversation's newer plan, if there is one."""
    with _LOCK:
        plan = _PENDING.get(request_id)
        if plan is None:
            return None, None
        plan.status = "outdated"
        if _APPROVED.get(plan.conversation_id) is plan:
            _APPROVED.pop(plan.conversation_id)
        newer = next(
            (
                p
                for p in _PENDING.values()
                if p.conversation_id == plan.conversation_id and p.status == "pending"
            ),
            None,
        )
        return plan, newer


def stricter_mode(plan: PendingPlan, tap: int | None = None) -> str | None:
    """#1962: the name of the mode the chat (or topic) is in now, or was in at
    this *tap*, if that is stricter than Codex's for an approved plan. Not asked for
    Antigravity: its approved run has no shell and edits in the project only,
    as its card says, whatever the chat's mode."""
    from ..arrival_mode import stricter_than_plan

    if plan.engine != "codex" or "options" in plan.extra or plan.channel_id is None:
        return None
    return stricter_than_plan(
        plan.channel_id, plan.thread_id, plan.engine, approve_mode(plan.engine), tap
    )


def refuse(plan: PendingPlan, why: str) -> str:
    """#1962: nobody can approve this plan any more. Its card's text, for good."""
    plan.extra["refused"] = why
    drop_approval(plan.request_id)
    return plan_card_text(plan, "outdated")


def refuse_if_stricter(request_id: str) -> str | None:
    """#1962: asked as an open card goes out: its text without buttons if the
    chat has become stricter since the plan was ready."""
    plan = peek(request_id, None)
    if plan is None or plan.status != "pending":
        return None
    mode = stricter_mode(plan)
    return refuse(plan, STRICTER_MODE.format(mode)) if mode is not None else None


def note_card_message(request_id: str, message_id: int) -> None:
    """Where the card was posted, for a reply to it (#1829)."""
    with _LOCK:
        plan = _PENDING.get(request_id)
        if plan is not None:
            plan.extra["message_id"] = message_id


def close_question(channel_id: Any, message_id: Any) -> str | None:
    """#1922: the answer tapped on this card was cancelled before it ran.
    Returns the card's text now."""
    with _LOCK:
        for plan in _PENDING.values():
            if (plan.channel_id, plan.extra.get("message_id")) == (
                channel_id,
                message_id,
            ):
                plan.status, plan.extra["retired"] = "superseded", "closed"
                return plan_card_text(plan, "closed")
    return None


def note_incomplete(request_id: str) -> str | None:
    """Part of the final with the plan didn't arrive: nobody could read it
    all, so it can't be approved. Its card's text then (None: not a plan)."""
    with _LOCK:
        plan = _PENDING.get(request_id)
        if plan is None or plan.extra.get("options") is not None:
            return None
        plan.extra["cut"] = True
        return f"{_text(plan.engine).head} — {plan.name}\n\n{INCOMPLETE_CAPTION}"


def reply_plan(
    channel_id: int,
    reply_id: int | None,
    sender_id: int | None,
    thread_filter: Callable[[int | None], bool] | None,
) -> PendingPlan | None:
    """#1829: the plan a message is about: the card it replies to, else (a
    message that replies to nothing) the plan its own sender just tapped Let's
    discuss on, once. Its conversation need not be the chat's own.

    Any message of that person here uses the tap up, wherever it goes; so does
    a change of the chat's project, engine or permission mode
    (:func:`end_discussion`).

    Only where the prompt goes, like a reply to the plan's final: it runs in
    the chat's own mode and never answers the card."""
    found: PendingPlan | None = None
    with _LOCK:
        _sweep(_now())
        plans = [p for p in _PENDING.values() if p.channel_id == channel_id]
        for plan in plans:
            if (
                sender_id is not None
                and plan.extra.get("discussed_by") == sender_id
                and (thread_filter is None or thread_filter(plan.thread_id))
            ):
                plan.extra.pop("discussed_by")
                if plan.status == "discuss" and (
                    found is None
                    or plan.extra["discussed_at"] >= found.extra["discussed_at"]
                ):
                    found = plan  # the latest tap wins
        if reply_id is not None:
            return next(
                (p for p in plans if p.extra.get("message_id") == reply_id), None
            )
    return found


def end_discussion(
    channel_id: int | str, thread_id: int | None = None, *, engine: str | None = None
) -> None:
    """#1829: the chat (``thread_id``: that topic) now has another project,
    engine or permission mode (*engine*'s), so the next message after Let's
    discuss is an ordinary one."""
    with _LOCK:
        for plan in _PENDING.values():
            if (
                plan.channel_id == channel_id
                and (thread_id is None or (plan.thread_id or 1) == thread_id)
                and engine in (None, plan.engine)
            ):
                plan.extra.pop("discussed_by", None)


def take_approved(conversation_id: str) -> PendingPlan | None:
    with _LOCK:
        return _APPROVED.pop(conversation_id, None)


def approve_context(plan: PendingPlan) -> RunContext:
    """The resumed run's context: the plan run's own project/branch, with
    the run's permission mode set to Workspace (Codex: Ask me, D2), applied
    for that run only, like a cron's own ``permission_mode``."""
    from ..context import RunContext

    base = plan.context if plan.context is not None else RunContext()
    # Not a trigger's run any more: an ``at:`` plan approved from the chat
    # is a person's decision.
    return replace(
        base,
        permission_mode=approve_mode(plan.engine),
        trigger_source=None,
        run_id=None,  # #1120
        strict_webhook=False,  # #1118
        approved_plan=plan.request_id,
    )


# #965 plan-auto: the scheduler's ``enqueue_resume`` (installed by the
# Telegram loop), so the bridge can queue the approved run with no tap.
_ENQUEUE: Callable[..., Awaitable[None]] | None = None
_RESOLVE_CWD: Callable[[Any], Any] | None = None


def install_enqueue(
    fn: Callable[..., Awaitable[None]] | None,
    resolve_cwd: Callable[[Any], Any] | None = None,
) -> None:
    """``resolve_cwd`` is the runtime's ``resolve_run_cwd``: plan-auto keeps
    the Approve tap's moved-project check."""
    global _ENQUEUE, _RESOLVE_CWD
    _ENQUEUE, _RESOLVE_CWD = fn, resolve_cwd


async def enqueue_approved(request_id: str, *, reply_to: int) -> bool | None:
    """Queue an auto-approved plan's run in its chat, the same follow-up an
    Approve tap queues. False when there is no plan or no scheduler. None: a
    message sent since comes first (#1925), so take the approval back."""
    from ..model import ResumeToken

    with _LOCK:
        plan = _PENDING.get(request_id)
    if _ENQUEUE is None or plan is None or plan.channel_id is None:
        return False
    context = approve_context(plan)
    if plan.cwd is not None:
        # As the Approve tap: never carry a plan out somewhere else.
        try:
            # #1298: off the event loop (git calls).
            cwd = (
                await anyio.to_thread.run_sync(_RESOLVE_CWD, context)
                if _RESOLVE_CWD is not None
                else None
            )
        except Exception:  # noqa: BLE001 — treated as "moved"
            cwd = None
        if cwd is None or str(cwd) != plan.cwd:
            logger.warning(
                "antigravity.plan.cwd_changed",
                request_id=request_id,
                session_id=plan.conversation_id,
                path="auto",
            )
            return False
    if on_hold(plan) or overtaken(
        request_id
    ):  # no await from here to its place in the queue
        return None
    await _ENQUEUE(
        plan.channel_id,
        reply_to,
        approve_prompt(plan.engine),
        ResumeToken(engine=plan.engine, value=plan.conversation_id),
        context,
        plan.thread_id,
    )
    return True


def _reset_for_tests() -> None:
    install_message_waiting(None)
    with _LOCK:
        _PENDING.clear()
        _APPROVED.clear()
        _PLANNING.clear()
        _STARTING.clear()
