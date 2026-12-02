"""Approve / Deny / Keep planning on a plan card (Codex app-server, #965).

The card is posted after a Plan first turn's final (``utils/plan_card``
builds it; the bridge sends it). The plan turn has already ended, so every
answer acts on the *conversation*, not on a waiting process:

- **Approve** resumes the conversation in Ask me mode with
  ``CODEX_APPROVE_PROMPT`` — a queued follow-up in this chat, so it waits for
  and holds the session like a reply would.
- **Deny** runs nothing; the conversation stays resumable.
- **Keep planning** runs nothing either: the user's next message is a plan
  turn on the same conversation, which rewrites the plan and posts a new card.

Callback data: ``plan_card:<approve|deny|discuss>:<request id>``.
"""

from __future__ import annotations

from ...commands import CommandBackend, CommandContext, CommandResult
from ...logging import get_logger
from ...model import ResumeToken
from ...transport import MessageRef, RenderedMessage
from ...utils import plan_card
from .ask_question import _ALREADY_ANSWERED_TOAST

logger = get_logger(__name__)

_EARLY_TOASTS = {
    "approve": "Approved",
    "deny": "Denied",
    "discuss": "Keep planning…",
}
_EXPIRED_TOAST = "This plan has expired"
_SUPERSEDED_TOAST = "A newer plan replaced this one"

_EXPIRED_TEXT = (
    "⚠️ This plan card has expired (or Untether restarted) — send a message "
    "to keep planning, then approve the new plan."
)
_SUPERSEDED_TEXT = "ℹ️ A newer plan replaced this one — use the latest card."
_ALREADY_TEXT = f"ℹ️ {_ALREADY_ANSWERED_TOAST}"
_UNAVAILABLE_TEXT = "⚠️ Untether couldn't start the approved run here — try again."
_MOVED_TEXT = (
    "⚠️ This chat's project directory changed since the plan was written, so "
    "Untether won't carry it out — send a message to plan again."
)


def _parse(args_text: str) -> tuple[str, str] | None:
    action, _, request_id = (args_text or "").partition(":")
    action = action.lower()
    if action not in plan_card.ACTIONS or not request_id:
        return None
    return action, request_id


def _early_toast(action: str, plan: plan_card.PendingPlan | None) -> str:
    if action == "discuss" and plan is not None:
        return plan_card.discuss_toast(plan.engine)
    return _EARLY_TOASTS[action]


def _refusal_toast(reason: str) -> str:
    if reason == "superseded":
        return _SUPERSEDED_TOAST
    if reason == "expired":
        return _EXPIRED_TOAST
    return _ALREADY_ANSWERED_TOAST


def _refusal_text(reason: str) -> str:
    if reason == "superseded":
        return _SUPERSEDED_TEXT
    if reason == "expired":
        return _EXPIRED_TEXT
    return _ALREADY_TEXT


class PlanCardCommand:
    """Callback backend for the plan card."""

    id = "plan_card"
    description = "Answer a plan card"
    answer_early = True
    # #1068: button taps only — not in the command menu.
    callback_only = True

    @staticmethod
    def early_answer_toast(
        args_text: str,
        *,
        channel_id: int | None = None,
        claim_owner: str | None = None,
    ) -> str | None:
        """Claim the card for this tap before the dispatcher's first await
        (#685 parity), so a double tap can't toast — or act — twice."""
        parsed = _parse(args_text)
        if parsed is None:
            return None
        action, request_id = parsed
        try:
            if claim_owner is None:
                plan = plan_card.peek(request_id, channel_id)
                if plan is None:
                    return _EXPIRED_TOAST
                if plan.status in ("pending", "discuss"):
                    return _early_toast(action, plan)
                return _refusal_toast(
                    "superseded" if plan.status == "superseded" else "answered"
                )
            reason, plan = plan_card.claim(request_id, channel_id, claim_owner)
        except Exception:  # noqa: BLE001 — a toast must never take out the tap
            logger.debug("plan_card.early_toast_failed", exc_info=True)
            return _EARLY_TOASTS[action]
        return _early_toast(action, plan) if reason == "ok" else _refusal_toast(reason)

    @staticmethod
    def release_early_claim(owner: str) -> None:
        plan_card.release(owner)

    async def handle(self, ctx: CommandContext) -> CommandResult | None:
        parsed = _parse(ctx.args_text)
        if parsed is None:
            logger.warning("plan_card.invalid_callback", args_text=ctx.args_text)
            return CommandResult(text="Invalid plan callback", notify=False)
        action, request_id = parsed
        channel_id = ctx.message.channel_id
        owner = ctx.callback_query_id or f"plan-card-{id(ctx)}"
        reason, plan = plan_card.claim(request_id, channel_id, owner)
        card_ref = MessageRef(
            channel_id=channel_id,
            message_id=ctx.message.message_id,
            thread_id=ctx.message.thread_id,
        )
        if reason != "ok" or plan is None:
            logger.info(
                "plan_card.tap_refused",
                request_id=request_id,
                action=action,
                reason=reason,
                channel_id=channel_id,
            )
            if reason != "claimed" and await self._retire_card(
                ctx, card_ref, plan, reason
            ):
                return None
            return CommandResult(text=_refusal_text(reason), notify=False)

        if action == "approve":
            enqueue = getattr(ctx.executor, "enqueue_resume", None)
            if enqueue is None:
                plan_card.release(owner)
                logger.warning("plan_card.approve_unavailable", request_id=request_id)
                return CommandResult(text=_UNAVAILABLE_TEXT, notify=True)
            context = plan_card.approve_context(plan)
            if plan.cwd is not None:
                try:
                    cwd = ctx.runtime.resolve_run_cwd(context)
                except Exception:  # noqa: BLE001 — treated as "moved"
                    cwd = None
                if cwd is None or str(cwd) != plan.cwd:
                    plan_card.resolve(request_id, "deny")
                    logger.warning(
                        "plan_card.cwd_changed",
                        request_id=request_id,
                        session_id=plan.conversation_id,
                    )
                    await self._edit_card(ctx, card_ref, plan, "deny")
                    return CommandResult(text=_MOVED_TEXT, notify=True)
            plan_card.resolve(request_id, "approve")
            await self._edit_card(ctx, card_ref, plan, "approve")
            await enqueue(
                plan_card.approve_prompt(plan.engine),
                ResumeToken(engine=plan.engine, value=plan.conversation_id),
                context=context,
                reply_to_message_id=ctx.message.message_id,
                thread_id=plan.thread_id,
            )
            logger.info(
                "plan_card.decision",
                decision="approve",
                path="resume",
                request_id=request_id,
                session_id=plan.conversation_id,
                engine=plan.engine,
            )
            return None

        plan_card.resolve(request_id, action)
        await self._edit_card(ctx, card_ref, plan, action)
        logger.info(
            "plan_card.decision",
            decision=action,
            request_id=request_id,
            session_id=plan.conversation_id,
            engine=plan.engine,
        )
        return None

    @classmethod
    async def _retire_card(
        cls,
        ctx: CommandContext,
        ref: MessageRef,
        plan: plan_card.PendingPlan | None,
        reason: str,
    ) -> bool:
        if plan is None:
            text = _EXPIRED_TEXT
        else:
            if reason == "superseded":
                plan_card.mark_retired(plan.request_id)
            text = plan_card.card_text(plan.name, plan.status, engine=plan.engine)
        return await cls._edit_text(ctx, ref, text)

    @classmethod
    async def _edit_card(
        cls,
        ctx: CommandContext,
        ref: MessageRef,
        plan: plan_card.PendingPlan,
        decision: str,
    ) -> None:
        text = plan_card.card_text(plan.name, decision, engine=plan.engine)
        await cls._edit_text(ctx, ref, text)

    @staticmethod
    async def _edit_text(ctx: CommandContext, ref: MessageRef, text: str) -> bool:
        try:
            edited = await ctx.executor.edit(
                ref,
                RenderedMessage(
                    text=text,
                    extra={"reply_markup": {"inline_keyboard": []}},
                ),
            )
        except Exception:  # noqa: BLE001 — don't fail the handler over an edit
            logger.debug("plan_card.edit_failed", exc_info=True)
            return False
        return edited is not None


BACKEND: CommandBackend = PlanCardCommand()
