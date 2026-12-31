"""Approve / Deny / Let's discuss on an Antigravity plan card (#981).

The card is posted after a Plan first turn's final (``utils/antigravity_plan``
builds it; the bridge sends it). agy's plan turn has already ended, so every
answer acts on the *conversation*, not on a waiting process:

- **Approve** resumes the conversation in Workspace mode with
  ``APPROVE_PROMPT`` — a queued follow-up in this chat, so it waits for and
  holds the session like a reply would (P-H3c).
- **Deny** runs nothing; the conversation stays resumable.
- **Let's discuss** runs nothing either: the user's next message is a plan
  turn on the same conversation (the chat is still in Plan first), which
  rewrites the plan and posts a new card.

Callback data: ``agy_plan:<approve|deny|discuss>:<request id>``.

#1688: Codex's async question card uses ``agy_plan:a<i>:<request id>``; a tap
resumes the thread with option *i* as the next user message, like Approve.

Codex's plan card (#965, D4) uses the same callback: the plan's ``engine``
picks the resume token, the approve prompt ("Implement the plan.") and the
approved run's mode (Ask me); "Let's discuss" reads "Keep planning".
"""

from __future__ import annotations

import contextlib
from dataclasses import replace

import anyio

from ... import arrival_mode
from ...commands import CommandBackend, CommandContext, CommandResult
from ...context import RunContext
from ...logging import get_logger
from ...model import ResumeToken
from ...runner import review_card_ref
from ...runners.run_options import held_mode
from ...scheduler import ThreadJob
from ...transport import MessageRef, RenderedMessage, SendOptions, Transport
from ...utils import antigravity_plan
from .. import arrival_order, settings_barrier
from ..approval_originator import note_message_sender
from .ask_question import _ALREADY_ANSWERED_TOAST

logger = get_logger(__name__)

_EARLY_TOASTS = {
    "approve": "Approved",
    "deny": "Denied",
    "discuss": "Let's discuss…",
    antigravity_plan.ANSWER: "Sending your answer…",
}
_EXPIRED_TOAST = "This plan has expired"
_SETTINGS_FIRST_TOAST = "Your settings change comes first…"  # #1962
_SUPERSEDED_TOAST = "A newer plan replaced this one"
_CLOSED_TOAST = "This plan is no longer current"
# #1299, #1822: a newer message comes first (arrived, queued, or being planned).
_PLANNING_TOAST = "{engine} is still working on your last message"

_EXPIRED_TEXT = (
    "⚠️ This plan card has expired (or Untether restarted) — send a message "
    "to keep planning, then approve the new plan."
)
_SUPERSEDED_TEXT = "ℹ️ A newer plan replaced this one — use the latest card."
_CLOSED_TEXT = "ℹ️ This plan is no longer current, so nothing was approved."
_PLANNING_TEXT = {
    "antigravity": (
        "ℹ️ Antigravity is still working on your last message, so this plan is on "
        "hold. If no new plan comes, you can approve this one afterwards."
    ),
    "codex": (
        "ℹ️ Codex is still working on your last message, so this plan is on hold. "
        "Your message replaces it, unless it never runs (/cancel)."
    ),
}
# #1822: the approved run found that the conversation had moved on.
_OUTDATED_TEXT = (
    "⚠️ The plan you approved wasn't carried out: the conversation moved on, or "
    "the plan changed, before {engine} could start. Nothing was changed."
)
_OUTDATED_NEWER = " The newer plan is on the card above: check it, then approve that."
_OUTDATED_NONE = " Send a message to get a new plan."
# #1874: a stricter mode came between a plan-auto approval and its run.
_STRICTER_TEXT = (
    "⚠️ The plan above wasn't carried out, and nothing was changed: this chat is in "
    "a stricter mode now, or its mode is being changed right now. "
    "Send a message to go on."
)
_NOT_WHOLE_TEXT = (
    "⚠️ This plan wasn't shown in full, so it can't be approved. Send a message "
    "asking for a shorter plan, or to see it again."
)
_MOVED_ON_TEXT = (
    "⚠️ Your answer wasn't sent: Codex is already on something newer. Send it as a"
    " message if it still matters."
)
_ALREADY_TEXT = f"ℹ️ {_ALREADY_ANSWERED_TOAST}"
_UNAVAILABLE_TEXT = "⚠️ Untether couldn't start the approved run here — try again."
_MOVED_TEXT = (
    "⚠️ This chat's project directory changed since the plan was written, so "
    "Untether won't carry it out — send a message to plan again."
)


def _parse(args_text: str) -> tuple[str, str] | None:
    action, _, request_id = (args_text or "").partition(":")
    action = action.lower()
    known = action in antigravity_plan.ACTIONS
    if not (known or antigravity_plan.answer_index(action) is not None):
        return None
    if not request_id:
        return None
    return action, request_id


def _toast_key(action: str) -> str:
    """``a<i>`` taps share one toast (#1688)."""
    if antigravity_plan.answer_index(action) is not None:
        return antigravity_plan.ANSWER
    return action


def _early_toast(action: str, plan: antigravity_plan.PendingPlan | None) -> str:
    if action == "discuss" and plan is not None:
        return antigravity_plan.discuss_toast(plan.engine)  # #965
    return _EARLY_TOASTS[_toast_key(action)]


def _engine_of(plan: antigravity_plan.PendingPlan | None) -> str:
    return plan.engine if plan is not None else "antigravity"


def _planning_toast(plan: antigravity_plan.PendingPlan | None) -> str:
    return _PLANNING_TOAST.format(engine=antigravity_plan.engine_name(_engine_of(plan)))


def _refusal_toast(reason: str, plan: antigravity_plan.PendingPlan | None) -> str:
    if reason == "superseded":
        return _SUPERSEDED_TOAST
    if reason == "closed":
        return _CLOSED_TOAST
    if reason == "planning":
        return _planning_toast(plan)
    if reason == "expired":
        return _EXPIRED_TOAST
    return _ALREADY_ANSWERED_TOAST


def _refusal_text(reason: str, plan: antigravity_plan.PendingPlan | None) -> str:
    if reason == "superseded":
        return _SUPERSEDED_TEXT
    if reason == "closed":
        return _CLOSED_TEXT
    if reason == "planning":
        return _PLANNING_TEXT[_engine_of(plan)]
    if reason == "expired":
        return _EXPIRED_TEXT
    return _ALREADY_TEXT


def _answer_context(
    plan: antigravity_plan.PendingPlan, chat_id: int, message_id: int
) -> RunContext | None:
    """#1688: an answer keeps the asking run's own context (the chat's mode).
    #1922: that of an approved plan's run has a mode of its own, Ask me, because
    its chat is in plan mode as a rule. In a chat that isn't, Ask me is a mode
    like any other: the strictest of it, the tap's and the chat's counts."""
    arrival_mode.adopt_tap(chat_id, message_id)
    if plan.context is None:
        return None
    # A person's answer, whatever started the run that asked (``/at``).
    context = replace(plan.context, trigger_source=None, run_id=None)
    tapped = arrival_mode.arrival_modes(chat_id, message_id, plan.engine)
    if (
        context.permission_mode is None
        or not tapped
        or tapped[0] in ("plan", "plan-auto")
    ):
        return context
    mode = held_mode(plan.engine, context.permission_mode, tapped[0], None)
    arrival_mode.hold_to(chat_id, message_id, plan.engine, mode or "")
    return replace(context, permission_mode=None)


async def _refused_by_mode(plan: antigravity_plan.PendingPlan) -> str | None:
    """#1962: why this Approve carries nothing out, if the chat was in a stricter
    mode when it was tapped. A change sent before the tap is waited for. The run
    itself doesn't ask again: a switch after the tap doesn't take it back."""
    if plan.engine != "codex":
        return None
    chat_id, tap = plan.channel_id or 0, arrival_mode.TAP.get()
    sent_before = arrival_mode.awaited(chat_id, tap)
    if not await settings_barrier.mode_settled(chat_id, sent_before):
        return antigravity_plan.MODE_NOT_SETTLED
    mode = antigravity_plan.stricter_mode(plan, tap)
    return antigravity_plan.STRICTER_MODE.format(mode) if mode is not None else None


class AntigravityPlanCommand:
    """Callback backend for the Antigravity plan card."""

    id = "agy_plan"
    description = "Answer an Antigravity plan card"
    answer_early = True
    accepted_toasts = frozenset(_EARLY_TOASTS.values())  # #1924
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
                plan = antigravity_plan.peek(request_id, channel_id)
                if plan is None:
                    return _EXPIRED_TOAST
                if plan.status in ("pending", "discuss"):
                    if antigravity_plan.on_hold(plan):
                        return _planning_toast(plan)
                    return _early_toast(action, plan)
                return _refusal_toast(
                    antigravity_plan.superseded_reason(plan)
                    if plan.status == "superseded"
                    else "answered",
                    plan,
                )
            reason, plan = antigravity_plan.claim(request_id, channel_id, claim_owner)
            if reason == "ok" and plan is not None and action == "approve":
                if plan.engine == "codex" and settings_barrier.mode_changing(
                    plan.channel_id or 0
                ):
                    return _SETTINGS_FIRST_TOAST
                mode = antigravity_plan.stricter_mode(plan, arrival_mode.TAP.get())
                if mode is not None:  # #1962: ``handle`` refuses it
                    return antigravity_plan.STRICTER_TOAST.format(mode)
        except Exception:  # noqa: BLE001 — a toast must never take out the tap
            logger.debug("antigravity.plan.early_toast_failed", exc_info=True)
            return _EARLY_TOASTS[_toast_key(action)]
        if reason == "ok":
            return _early_toast(action, plan)
        return _refusal_toast(reason, plan)

    @staticmethod
    def release_early_claim(owner: str) -> None:
        antigravity_plan.release(owner)

    async def handle(self, ctx: CommandContext) -> CommandResult | None:
        parsed = _parse(ctx.args_text)
        if parsed is None:
            logger.warning("antigravity.plan.invalid_callback", args_text=ctx.args_text)
            return CommandResult(text="Invalid plan callback", notify=False)
        action, request_id = parsed
        channel_id = ctx.message.channel_id
        owner = ctx.callback_query_id or f"agy-plan-{id(ctx)}"
        reason, plan = antigravity_plan.claim(request_id, channel_id, owner)
        card_ref = MessageRef(
            channel_id=channel_id,
            message_id=ctx.message.message_id,
            thread_id=ctx.message.thread_id,
        )
        if reason != "ok" or plan is None:
            logger.info(
                "antigravity.plan.tap_refused",
                request_id=request_id,
                action=action,
                reason=reason,
                channel_id=channel_id,
            )
            if reason not in ("claimed", "planning") and await self._retire_card(
                ctx, card_ref, plan, reason, action
            ):
                # #1074: the card now says why and has no buttons; the toast
                # said so too, so nothing more is posted.
                return None
            return CommandResult(text=_refusal_text(reason, plan), notify=False)

        index = antigravity_plan.answer_index(action)
        options = plan.extra.get("options")
        if index is not None and (
            not isinstance(options, list) or index >= len(options)
        ):
            antigravity_plan.release(owner)
            logger.warning("antigravity.plan.invalid_callback", args_text=ctx.args_text)
            return CommandResult(text="Invalid plan callback", notify=False)
        if action == "approve" and plan.extra.get("cut"):
            antigravity_plan.release(owner)
            return CommandResult(text=_NOT_WHOLE_TEXT, notify=False)
        if action == "approve" or index is not None:
            enqueue = getattr(ctx.executor, "enqueue_resume", None)
            if enqueue is None:
                antigravity_plan.release(owner)
                logger.warning(
                    "antigravity.plan.approve_unavailable", request_id=request_id
                )
                return CommandResult(text=_UNAVAILABLE_TEXT, notify=True)
            context = (
                antigravity_plan.approve_context(plan)
                if index is None
                else _answer_context(plan, channel_id, ctx.message.message_id)
            )
            if plan.cwd is not None:
                # Never carry a plan out somewhere else than it was written
                # for (a project's path or worktree can change in between).
                try:
                    # #1298: off the event loop (git calls).
                    cwd = await anyio.to_thread.run_sync(
                        ctx.runtime.resolve_run_cwd, context
                    )
                except Exception:  # noqa: BLE001 — treated as "moved"
                    cwd = None
                if cwd is None or str(cwd) != plan.cwd:
                    antigravity_plan.resolve(request_id, "deny")
                    logger.warning(
                        "antigravity.plan.cwd_changed",
                        request_id=request_id,
                        session_id=plan.conversation_id,
                    )
                    await self._edit_card(ctx, card_ref, plan, "deny")
                    return CommandResult(text=_MOVED_TEXT, notify=True)
            decision = "approve" if index is None else antigravity_plan.ANSWER
            prompt = antigravity_plan.approve_prompt(plan.engine)
            if index is not None:
                prompt = plan.extra["answer"] = options[index]  # type: ignore[index]
                command = arrival_order.answer_dropped()  # #1922
                if command or antigravity_plan.answer_overtaken(plan):
                    antigravity_plan.release(owner)
                    if command and arrival_order.answer_is_beaten():
                        return None  # #1948: the other tap says it
                    for card in antigravity_plan.retire([request_id], "closed"):
                        await self._edit_text(ctx, card_ref, card["text"])
                    text = (
                        arrival_order.answer_dropped_notice(command)
                        if command
                        else _MOVED_ON_TEXT
                    )
                    return CommandResult(text=text, notify=True)
            elif (refused := await _refused_by_mode(plan)) is not None:
                logger.info(
                    "antigravity.plan.tap_refused",
                    request_id=request_id,
                    action=action,
                    reason="stricter_mode",
                    channel_id=channel_id,
                )
                text = antigravity_plan.refuse(plan, refused)
                if await self._edit_text(ctx, card_ref, text):
                    return None  # #1074: the card says it
                return CommandResult(text=refused, notify=True)
            antigravity_plan.resolve(request_id, decision)
            # #388: the run replies to the card, a bot message: it's the tapper's.
            note_message_sender(
                channel_id, ctx.message.message_id, ctx.message.sender_id
            )
            # #1822: queued before the edit, which can wait on Telegram, so a
            # message sent meanwhile can't get ahead of it.
            await enqueue(
                prompt,
                ResumeToken(engine=plan.engine, value=plan.conversation_id),
                context=context,
                reply_to_message_id=ctx.message.message_id,
                thread_id=plan.thread_id,
            )
            if index is not None and arrival_order.answer_dropped():
                decision = "closed"  # as it was queued: its run says so
            await self._edit_card(ctx, card_ref, plan, decision)
            logger.info(
                "antigravity.plan.decision",
                decision=decision,
                path="resume",
                request_id=request_id,
                session_id=plan.conversation_id,
                engine=plan.engine,
            )
            return None

        antigravity_plan.resolve(request_id, action, tapped_by=ctx.message.sender_id)
        await self._edit_card(ctx, card_ref, plan, action)
        logger.info(
            "antigravity.plan.decision",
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
        plan: antigravity_plan.PendingPlan | None,
        reason: str,
        action: str = "",
    ) -> bool:
        """#1074: a tap on a card that can't be answered (replaced by a newer
        plan, expired, already answered) takes its buttons off, so it can't
        be tapped again. A tap still being acted on (``claimed``) is left to
        the tap that holds it."""
        if plan is None:  # expired, restarted, or another chat's card
            text = (
                antigravity_plan.QUESTION_EXPIRED_TEXT
                if antigravity_plan.answer_index(action) is not None
                else _EXPIRED_TEXT
            )
        else:
            if reason == "superseded":
                antigravity_plan.mark_retired(plan.request_id)
            text = antigravity_plan.plan_card_text(
                plan, "closed" if reason == "closed" else plan.status
            )
        return await cls._edit_text(ctx, ref, text)

    @classmethod
    async def _edit_card(
        cls,
        ctx: CommandContext,
        ref: MessageRef,
        plan: antigravity_plan.PendingPlan,
        decision: str,
    ) -> None:
        """The card shows the decision and loses its buttons, or what became
        of it: /new can drop the approved run before or during this edit."""
        for _ in range(2):
            gone = plan.status in ("outdated", "superseded")
            if gone:
                decision = (
                    "outdated"
                    if plan.status == "outdated"
                    else antigravity_plan.superseded_reason(plan)
                )
            await cls._edit_text(
                ctx, ref, antigravity_plan.plan_card_text(plan, decision)
            )
            if gone or plan.status not in ("outdated", "superseded"):
                return

    @staticmethod
    async def _edit_text(ctx: CommandContext, ref: MessageRef, text: str) -> bool:
        try:
            edited = await ctx.executor.edit(
                ref,
                RenderedMessage(
                    text=text,
                    extra={"entities": [], "reply_markup": {"inline_keyboard": []}},
                ),
            )
        except Exception:  # noqa: BLE001 — the decision stands either way
            logger.debug("antigravity.plan.card_edit_failed", exc_info=True)
            return False
        return edited is not None


async def close_dropped_answer(
    transport: Transport, job: ThreadJob, command: str
) -> None:
    """#1922: *command* took a tapped answer out of the queue: a message says so,
    and its card no longer says it was sent."""
    ref = job.answers
    assert ref is not None
    text = antigravity_plan.close_question(job.chat_id, ref.message_id)
    if text is not None:
        with contextlib.suppress(Exception):  # the message below says it too
            await transport.edit(
                ref=ref,
                message=RenderedMessage(
                    text=text,
                    extra={"entities": [], "reply_markup": {"inline_keyboard": []}},
                ),
                wait=False,
            )
    await transport.send(
        channel_id=job.chat_id,
        message=RenderedMessage(text=arrival_order.answer_dropped_notice(command)),
        options=SendOptions(reply_to=ref, thread_id=job.thread_id),
    )


async def hold_for_message(transport: Transport, request_id: str) -> None:
    """#1925: a message came between a plan that approved itself and its run.
    The message goes first, and the card gets its buttons back."""
    plan = antigravity_plan.take_back(request_id)
    if plan is None:
        return
    logger.info(
        "antigravity.plan.held_for_message",
        request_id=request_id,
        session_id=plan.conversation_id,
        engine=plan.engine,
    )
    ref = review_card_ref(request_id)
    if ref is None or plan.extra.get("cut"):  # no Approve under part of a plan
        return
    text = antigravity_plan.refuse_if_stricter(request_id)
    keyboard = []
    if text is None:
        text = (
            f"{antigravity_plan.plan_card_text(plan)}\n\n"
            f"{antigravity_plan.NEWER_MESSAGE_FIRST}"
        )
        keyboard = antigravity_plan.keyboard(request_id, engine=plan.engine)
    with contextlib.suppress(Exception):  # the message runs either way
        await transport.edit(
            ref=ref,
            message=RenderedMessage(
                text=text,
                extra={"entities": [], "reply_markup": {"inline_keyboard": keyboard}},
            ),
            wait=False,
        )


async def refuse_outdated(
    transport: Transport,
    request_id: str,
    *,
    chat_id: int,
    reply_to: int,
    thread_id: int | None,
    stricter: bool = False,
) -> None:
    """#1822: the approved run was about to start, but the conversation no
    longer holds the plan that was approved. Nothing runs: the card says so,
    and a message points at the newer plan's card, if there is one.
    ``stricter`` (#1874): the chat's mode has become stricter since. For a plan
    that approved itself, or one that needs a further tap (Run anyway)."""
    plan, newer = antigravity_plan.drop_approval(request_id)
    logger.warning(
        "antigravity.plan.approval_outdated",
        request_id=request_id,
        session_id=plan.conversation_id if plan is not None else None,
        newer=newer.request_id if newer is not None else None,
        stricter=stricter,
    )
    if plan is not None:
        text = antigravity_plan.plan_card_text(plan, "outdated")
        ref = review_card_ref(request_id)
        if ref is not None:
            with contextlib.suppress(Exception):  # the message below says it too
                await transport.edit(
                    ref=ref,
                    message=RenderedMessage(
                        text=text,
                        extra={"entities": [], "reply_markup": {"inline_keyboard": []}},
                    ),
                )
    newer_ref = review_card_ref(newer.request_id) if newer is not None else None
    text = _OUTDATED_TEXT.format(engine=antigravity_plan.engine_name(_engine_of(plan)))
    text += _OUTDATED_NEWER if newer is not None else _OUTDATED_NONE
    await transport.send(
        channel_id=chat_id,
        message=RenderedMessage(text=_STRICTER_TEXT if stricter else text),
        options=SendOptions(
            reply_to=newer_ref
            or MessageRef(channel_id=chat_id, message_id=reply_to, thread_id=thread_id),
            thread_id=thread_id,
        ),
    )


BACKEND: CommandBackend = AntigravityPlanCommand()
