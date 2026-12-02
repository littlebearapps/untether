"""Plan card store and rendering for Plan-mode engines (Codex app-server, #965).

Everything here is pure or touches only this module's state; the runner,
the bridge and the ``plan_card`` callback backend call into it.
"""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from ..logging import get_logger

if TYPE_CHECKING:
    from ..context import RunContext

logger = get_logger(__name__)

CALLBACK_PREFIX = "plan_card"
ACTIONS = ("approve", "deny", "discuss")

PENDING_TTL_S = 24 * 3600.0
_PENDING_MAX = 256


def approved_header(name: str) -> str:
    return f"📋 Plan (approved) — `{name}`"


# #835: an unattended Plan first run posts its plan and changes nothing.
UNATTENDED_DENIED_LABEL = "plan approval"


# The unattended hint's words per engine: config section, mode, mode label.
_HINT_WORDS = {
    "codex": ("[engines.codex]", "auto", "Full auto"),  # #965
}


def unattended_hint(
    trigger: str, source: str | None = None, *, engine: str = "codex"
) -> str:
    """The 🔒 footer's remedy for an unattended Plan first run. *source* is
    where the mode came from (#1159, ``permission_mode_source``)."""
    section, mode, label = _HINT_WORDS.get(engine, _HINT_WORDS["codex"])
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
DISCUSS_LABEL = "💬 Keep planning"

_DENY_TEXT = (
    "❌ Plan denied — nothing was changed. Send a message to keep "
    "planning, or /new to start over."
)
_SUPERSEDED_TEXT = "ℹ️ Replaced by a newer plan — use the latest card."

# #965 (D4): Codex's plan card.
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
    "deny": _DENY_TEXT,
    "discuss": (
        "💬 Keep planning — reply with what to change and Codex will revise the plan."
    ),
    "superseded": _SUPERSEDED_TEXT,
}


@dataclass(frozen=True, slots=True)
class _EngineText:
    head: str
    caption: str
    status: dict[str, str]
    discuss_label: str
    discuss_toast: str
    approve_prompt: str
    approve_mode: str  # the approved run's permission mode


_ENGINE_TEXT = {
    "codex": _EngineText(
        "📋 Codex's plan is ready",
        CODEX_CARD_CAPTION,
        _CODEX_STATUS_TEXT,
        DISCUSS_LABEL,
        "Keep planning…",
        CODEX_APPROVE_PROMPT,
        "ask",  # D2: Ask me
    ),
}


def _text(engine: str) -> _EngineText:
    return _ENGINE_TEXT.get(engine, _ENGINE_TEXT["codex"])


def callback_data(action: str, request_id: str) -> str:
    return f"{CALLBACK_PREFIX}:{action}:{request_id}"


def keyboard(request_id: str, *, engine: str = "codex") -> list[list[dict[str, str]]]:
    return [
        [
            {
                "text": APPROVE_LABEL,
                "callback_data": callback_data("approve", request_id),
            },
            {"text": DENY_LABEL, "callback_data": callback_data("deny", request_id)},
        ],
        [
            {
                "text": _text(engine).discuss_label,
                "callback_data": callback_data("discuss", request_id),
            }
        ],
    ]


def approve_prompt(engine: str) -> str:
    return _text(engine).approve_prompt


def discuss_toast(engine: str) -> str:
    return _text(engine).discuss_toast


def card_text(name: str, decision: str | None = None, *, engine: str = "codex") -> str:
    text = _text(engine)
    head = f"{text.head} — {name}"
    if decision is None:
        return f"{head}\n\n{text.caption}"
    return f"{head}\n\n{text.status.get(decision, decision)}"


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
    engine: str = "codex"


_LOCK = threading.Lock()
_PENDING: dict[str, PendingPlan] = {}
# conversation id → the plan whose Approve is waiting for its resumed run.
_APPROVED: dict[str, PendingPlan] = {}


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
    engine: str = "codex",
) -> PendingPlan:
    """A new plan card; earlier pending cards of the conversation are
    superseded (only the newest plan can be approved)."""
    now = _now()
    with _LOCK:
        _sweep(now)
        superseded = _supersede_locked(conversation_id)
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
        )
        if superseded:
            plan.extra["superseded"] = superseded
        _PENDING[rid] = plan
    return plan


def _supersede_locked(conversation_id: str) -> list[str]:
    retired: list[str] = []
    for plan in _PENDING.values():
        if plan.conversation_id == conversation_id and plan.status in (
            "pending",
            "discuss",
        ):
            plan.status = "superseded"
            retired.append(plan.request_id)
    return retired


def supersede(conversation_id: str) -> list[str]:
    """A new plan turn on this conversation started: older cards can't be
    approved any more (their plan is being rewritten). Returns their ids."""
    with _LOCK:
        return _supersede_locked(conversation_id)


def retire(request_ids: list[str]) -> list[dict[str, str]]:
    """#1074: ``{"id", "text"}`` for each superseded card still showing its
    buttons, for the bridge to edit (``runner.RETIRED_CARDS_KEY``). Each card
    is handed out once; a tap on it retires it too (``mark_retired``)."""
    out: list[dict[str, str]] = []
    with _LOCK:
        for rid in request_ids:
            plan = _PENDING.get(rid)
            if plan is None or plan.status != "superseded":
                continue
            if plan.extra.get("retired"):
                continue
            plan.extra["retired"] = True
            out.append(
                {
                    "id": rid,
                    "text": card_text(plan.name, "superseded", engine=plan.engine),
                }
            )
    return out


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
    ``superseded`` / ``answered``. Synchronous: two taps can't both win."""
    with _LOCK:
        _sweep(_now())
        plan = _visible(_PENDING.get(request_id), channel_id)
        if plan is None:
            return "expired", None
        if plan.status == "claimed":
            return ("ok", plan) if plan.claim_owner == owner else ("claimed", plan)
        if plan.status == "superseded":
            return "superseded", plan
        if plan.status in ("pending", "discuss"):
            plan.extra["prior_status"] = plan.status
            plan.status = "claimed"
            plan.claim_owner = owner
            return "ok", plan
        return "answered", plan


def release(owner: str) -> None:
    """Undo a claim *owner* still holds (its handler failed or never ran)."""
    with _LOCK:
        for plan in _PENDING.values():
            if plan.status == "claimed" and plan.claim_owner == owner:
                plan.status = plan.extra.pop("prior_status", "pending")
                plan.claim_owner = None


def resolve(request_id: str, decision: str) -> PendingPlan | None:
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
        if decision == "approve":
            _APPROVED[plan.conversation_id] = plan
        return plan


def take_approved(conversation_id: str) -> PendingPlan | None:
    with _LOCK:
        return _APPROVED.pop(conversation_id, None)


def approve_context(plan: PendingPlan) -> RunContext:
    """The resumed run's context: the plan run's own project/branch, with
    the run's permission mode set to Ask me (Codex D2), applied for that run
    only, like a cron's own ``permission_mode``."""
    from ..context import RunContext

    base = plan.context if plan.context is not None else RunContext()
    return replace(
        base,
        permission_mode=_text(plan.engine).approve_mode,
        trigger_source=None,
        run_id=None,  # #1120
        strict_webhook=False,  # #1118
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


async def enqueue_approved(request_id: str, *, reply_to: int) -> bool:
    """Queue an auto-approved plan's run in its chat, the same follow-up an
    Approve tap queues. False when there is no plan or no scheduler."""
    from ..model import ResumeToken

    with _LOCK:
        plan = _PENDING.get(request_id)
    if _ENQUEUE is None or plan is None or plan.channel_id is None:
        return False
    context = approve_context(plan)
    if plan.cwd is not None:
        try:
            cwd = _RESOLVE_CWD(context) if _RESOLVE_CWD is not None else None
        except Exception:  # noqa: BLE001 — treated as "moved"
            cwd = None
        if cwd is None or str(cwd) != plan.cwd:
            logger.warning(
                "plan_card.cwd_changed",
                request_id=request_id,
                session_id=plan.conversation_id,
                path="auto",
            )
            return False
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
    with _LOCK:
        _PENDING.clear()
        _APPROVED.clear()
