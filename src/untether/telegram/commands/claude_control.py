"""Command backend for handling Claude Code control requests (approve/deny buttons)."""

from __future__ import annotations

from ...commands import CommandBackend, CommandContext, CommandResult
from ...interactive.registry import (
    _REQUEST_TO_SESSION,
    _REQUEST_TO_TOOL_NAME,
    ControlLookup,
    ControlRequestStatus,
    ControlSendResult,
    Decision,
    HandledControl,
    claim_control_request,
    classify_control_request,
    control_request_origin,
    mark_request_handled,
    new_control_claim_owner,
    on_session_dropped,
    release_control_claims,
    respond,
    respond_to_control_request,
    responder_for,
    session_alive,
)
from ...logging import get_logger
from ...runner_bridge import (
    ENGINE_NAMES,
    delete_outline_messages,
    register_ephemeral_message,
    retire_answered_keyboard,
)

# Claude's plan flow (Pause & Outline, post-outline approval) stays Claude's.
from ...runners.claude import (
    approve_outline,
    clear_outline,
    mark_outline_pending,
    plan_approved_feedback,
    synthetic_session,
)
from ...transport import MessageRef, RenderedMessage
from ..tap_guard import buttons_replaced
from .ask_question import _ALREADY_ANSWERED_TOAST

logger = get_logger(__name__)

# Tracks the "📋 Asked Claude Code to outline the plan" message ref per session,
# so the post-outline approve/deny can edit it instead of sending a 2nd message.
_DISCUSS_FEEDBACK_REFS: dict[str, MessageRef] = {}


def _drop_discuss_feedback_ref(session_id: str) -> str | None:
    """Session cleanup: forget the session's discuss feedback ref (#960 —
    run by the registry's ``drop_session``, so the runner needs no import
    of Telegram code)."""
    if _DISCUSS_FEEDBACK_REFS.pop(session_id, None) is not None:
        return "discuss_feedback_ref"
    return None


on_session_dropped(_drop_discuss_feedback_ref)


_DISCUSS_DENY_MESSAGE = (
    "STOP. Do NOT call ExitPlanMode yet.\n\n"
    "The user clicked 'Pause & Outline Plan' in Telegram. This is a direct user instruction.\n\n"
    "The user is on a mobile device (Telegram bridge). They can ONLY see your assistant text "
    "messages — tool calls, thinking blocks, file contents, and terminal UI are invisible. "
    "It does not matter what you already know, have planned, or previously wrote in thinking. "
    "The user did NOT see it. You must write the plan as visible text so they can read it "
    "on their phone.\n\n"
    "YOUR IMMEDIATE NEXT ACTION — write a plan outline as a visible assistant message:\n"
    "- Every file you will create or modify (full paths)\n"
    "- What specific changes in each file\n"
    "- The execution order and any key decisions or risks\n"
    "- At least 15 lines of visible text\n\n"
    "ONLY after writing the outline, call ExitPlanMode. The system will show Approve/Deny "
    "buttons to the user. Wait for them to respond.\n\n"
    "WARNING: If you call ExitPlanMode without writing the outline first, it WILL be "
    "automatically rejected. Write the outline, then call ExitPlanMode."
)

_DENY_MESSAGE = (
    "User denied via Telegram (Untether bridge). They cannot see your tool calls "
    "or terminal UI — only your assistant text messages are visible to them. "
    "Explain what you were about to do and ask how they'd like to proceed, "
    "as a visible message in the chat."
)

_EXIT_PLAN_DENY_MESSAGE = (
    "User DENIED your plan via Telegram (Untether bridge). "
    "They do NOT want you to proceed with this plan. "
    "Do NOT call ExitPlanMode again. Instead, ask the user "
    "what they'd like changed, as a visible message in the chat."
)

_CHAT_DENY_MESSAGE = (
    "The user clicked 'Let's discuss' on your plan outline in Telegram. "
    "They want to talk about the plan before deciding.\n\n"
    "Ask the user what they'd like to discuss or change about the plan, "
    "as a visible message in the chat. Do NOT call ExitPlanMode — "
    "wait for the user to respond first."
)

_EARLY_TOASTS: dict[str, str] = {
    "approve": "Approved",
    "deny": "Denied",
    "discuss": "Outlining plan...",
    "chat": "Let's discuss...",
}

# #685: a tap on a request that is no longer pending says so, instead of
# toasting success for a tap that writes nothing.
_NO_LONGER_NEEDED_TOAST = "No longer needed"
_EXPIRED_TOAST = "This request has expired"
_NOT_FOUND_TEXT = (
    "⚠️ Control request not found or session ended \N{EM DASH} send a message"
    " to carry on"
)
_SESSION_ENDED_TEXT = (
    "⚠️ Session has ended — start a new run or resume with /claude continue"
)
_CANCELLED_TEXT = "⏹️ {name} withdrew this request — nothing to answer."

# #685: what the first resolution did, for the silent "already answered" line.
# Shared with #684 (cancelled / superseded).
_PRIOR_LABELS: dict[str, str] = {
    "approve": "approved",
    "deny": "denied",
    "discuss": "outline requested",
    "chat": "discussion requested",
    "auto": "answered automatically",
    "answer": "answered",
    "timeout": "timed out after 5 min (auto-denied)",
    # #980: Antigravity's gate has its own deadline.
    "gate_timeout": "timed out (denied)",
    "always": "approved (always for this command)",
    # #963: Codex's acceptForSession / cancel.
    "session": "allowed for the session",
    "stop": "stopped",
    "superseded": "replaced by the outlined plan",
}


def _prior_label(prior: HandledControl | None) -> str:
    if prior is None or prior.action is None:
        return "answered"
    return _PRIOR_LABELS.get(prior.action, "answered")


def _is_expired(prior: HandledControl | None) -> bool:
    return prior is not None and prior.outcome == "expired"


def _toast_for(
    lookup: ControlLookup, action: str, toasts: dict[str, str] = _EARLY_TOASTS
) -> str | None:
    """Early toast for a tap on a request in state ``lookup`` (#685)."""
    match lookup.status:
        case ControlRequestStatus.PENDING:
            return toasts.get(action)
        case ControlRequestStatus.CANCELLED:
            return _NO_LONGER_NEEDED_TOAST
        case ControlRequestStatus.NOT_FOUND:
            return _EXPIRED_TOAST
        case _:  # IN_FLIGHT / ALREADY_HANDLED
            if _is_expired(lookup.prior):
                return _EXPIRED_TOAST
            # #945: the toast is the whole answer (no chat line follows).
            return f"{_ALREADY_ANSWERED_TOAST} — {_prior_label(lookup.prior)}"


def _already_handled_result(
    status: ControlRequestStatus,
    prior: HandledControl | None,
    request_id: str,
    action: str,
) -> CommandResult | None:
    """The answer to a tap on a request that was already resolved (#685).

    An expected user race (double tap, a tap that lost to the keyboard strip),
    so INFO — mirrors #698's ask-flow late tap. It never logs
    ``claude_control.sent``: that line means a response was written.

    #945: an already-answered tap gets no chat line — its early toast already
    says ``Already answered — <what>``. In a group chat each such line was a
    paced send queued ahead of the keyboard-swap edit, so stale taps on the
    answered request's buttons kept those buttons on screen for 10-17 s.
    """
    logger.info(
        "claude_control.already_handled",
        request_id=request_id,
        action=action,
        status=str(status),
        first_action=prior.action if prior is not None else None,
        outcome=prior.outcome if prior is not None else None,
    )
    if status is ControlRequestStatus.CANCELLED:
        engine = (prior.engine if prior is not None else None) or "claude"
        text = _CANCELLED_TEXT.format(name=ENGINE_NAMES.get(engine, engine))  # #1714
    elif _is_expired(prior):
        text = f"ℹ️ {_EXPIRED_TOAST} — {_prior_label(prior)}"
    else:
        return None
    return CommandResult(text=text, notify=False)


def _not_found_result(
    request_id: str,
    action: str,
    reason: str | None,
    *,
    channel_id: int | None = None,
) -> CommandResult:
    fields: dict[str, object] = {}
    if reason == "channel_mismatch":
        # #388 / #715: name both chats so a foreign tap (or a wrong binding)
        # is diagnosable. The tapping chat itself learns nothing.
        fields["channel_id"] = channel_id
        fields["origin_channel_id"] = control_request_origin(request_id)
    logger.warning(
        "claude_control.not_found",
        request_id=request_id,
        action=action,
        reason=reason,
        **fields,
    )
    return CommandResult(text=_NOT_FOUND_TEXT, notify=True)


async def _take_buttons_off(ctx: CommandContext) -> None:
    """#1935: a card nobody can answer any more keeps its text, not its
    buttons. Only if the message still has them (it can be the run's answer by
    now), and none of another request."""
    card = ctx.card or {}
    _, _, request = ctx.args_text.partition(":")
    rows = (card.get("reply_markup") or {}).get("inline_keyboard") or []
    data = [str(button.get("callback_data")) for row in rows for button in row]
    if (
        not card.get("text")
        or ctx.text not in data
        or not all(
            one.endswith(f":{request}") or one == "untether:cancel" for one in data
        )
        # ``card`` is from the tap: it can have become the answer since then.
        or buttons_replaced(
            int(ctx.message.channel_id), int(ctx.message.message_id), ctx.text
        )
    ):
        return
    extra = {
        "entities": card.get("entities") or [],
        "reply_markup": {"inline_keyboard": []},
    }
    try:
        await ctx.executor.edit(
            ctx.message, RenderedMessage(text=card["text"], extra=extra)
        )
    except Exception:  # noqa: BLE001 — the tap has its answer either way
        logger.debug("claude_control.buttons_not_removed", exc_info=True)


def _unsent_result(
    result: ControlSendResult,
    request_id: str,
    action: str,
    *,
    channel_id: int | None = None,
) -> CommandResult | None:
    """Result for a tap whose response was not written (#685) — or was
    written after the CLI withdrew the request, so it was ignored (#684)."""
    if result.status is ControlRequestStatus.NOT_FOUND:
        return _not_found_result(
            request_id, action, result.reason, channel_id=channel_id
        )
    if result.status is not ControlRequestStatus.PENDING:
        return _already_handled_result(result.status, result.prior, request_id, action)
    # Ours to answer, but the session was gone or the write failed.
    logger.warning(
        "claude_control.failed",
        request_id=request_id,
        action=action,
        reason=result.reason,
    )
    return CommandResult(text=_NOT_FOUND_TEXT, notify=True)


def _early_toast(
    args_text: str,
    toasts: dict[str, str],
    *,
    channel_id: int | None,
    claim_owner: str | None,
) -> str | None:
    action, _, request_id = (args_text or "").partition(":")
    action = action.lower()
    if action not in toasts or not request_id:
        return None
    try:
        if claim_owner is not None:
            lookup = claim_control_request(
                request_id,
                action=action,
                owner=claim_owner,
                channel_id=channel_id,
            )
        else:
            lookup = classify_control_request(request_id, channel_id=channel_id)
        return _toast_for(lookup, action, toasts)
    except Exception:  # noqa: BLE001 — a toast must never take out the tap
        logger.debug("claude_control.early_toast_failed", exc_info=True)
        return toasts.get(action)


def _claim_synthetic(
    ctx: CommandContext, request_id: str, action: str
) -> tuple[bool, CommandResult | None]:
    """Claim and resolve a synthetic ``da:<session>`` button (#685).

    These buttons answer nothing on the wire (the underlying ExitPlanMode was
    already auto-denied); the verdict is applied in Untether. So "was it still
    pending?" must be checked here, before acting — otherwise a Deny → Approve
    double tap re-applied the verdict and turned the deny into an approval.
    Everything between the check and the resolution is synchronous, so a
    concurrent tap can't slip in. Returns ``(True, None)`` when this tap now
    owns it, else ``(False, result)`` — the result to send, if any (#945).
    """
    channel_id = ctx.message.channel_id
    owner = ctx.callback_query_id or new_control_claim_owner()
    lookup = claim_control_request(
        request_id, action=action, owner=owner, channel_id=channel_id
    )
    if lookup.status is ControlRequestStatus.NOT_FOUND:
        return False, _not_found_result(
            request_id, action, lookup.reason, channel_id=channel_id
        )
    if lookup.status is not ControlRequestStatus.PENDING:
        return False, _already_handled_result(
            lookup.status, lookup.prior, request_id, action
        )
    # Resolve before the first await: pop the registration and record the
    # verdict. #683: marking it handled also lets the reconcile loop complete
    # the synthetic claude.discuss_approve.N action it belongs to.
    _REQUEST_TO_SESSION.pop(request_id, None)
    mark_request_handled(request_id, action=action, channel_id=channel_id)
    release_control_claims(owner)
    return True, None


class ClaudeControlCommand:
    """Command backend for Claude Code permission approval/denial."""

    id = "claude_control"
    description = "Handle Claude Code permission requests"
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
        """Return a toast string for immediate callback answering, or None.

        #685: the toast reflects the request's real state, not just the
        button's label — ``Already answered`` / ``No longer needed`` /
        ``This request has expired`` for a tap that will write nothing. With
        ``claim_owner`` (the callback query id) a pending request is reserved
        for this tap, synchronously, before the dispatcher's first ``await``;
        a concurrent second tap then sees it in flight. ``channel_id`` scopes
        the resolved-request lookup (#715). Never raises.
        """
        return _early_toast(
            args_text, _EARLY_TOASTS, channel_id=channel_id, claim_owner=claim_owner
        )

    @staticmethod
    def release_early_claim(owner: str) -> None:
        """Drop any claim ``owner``'s early toast still holds (#685)."""
        release_control_claims(owner)

    async def handle(self, ctx: CommandContext) -> CommandResult | None:
        result = await self._handle(ctx)
        if result is not None and (
            result.text.startswith((_NOT_FOUND_TEXT, _SESSION_ENDED_TEXT))
            or _EXPIRED_TOAST in result.text
        ):
            await _take_buttons_off(ctx)
        return result

    async def _handle(self, ctx: CommandContext) -> CommandResult | None:
        """Handle callback from approve/deny/discuss/chat buttons.

        Args:
            ctx: Command context with args_text="approve:request_id",
                 "deny:request_id", "discuss:request_id",
                 or "chat:request_id"

        Returns:
            CommandResult with feedback message, or None
        """
        # Parse args: "action:request_id"
        parts = ctx.args_text.split(":", 1)
        if len(parts) != 2:
            logger.warning(
                "claude_control.invalid_callback",
                args_text=ctx.args_text,
            )
            return CommandResult(
                text="Invalid control callback format",
                notify=False,
            )

        action, request_id = parts
        action = action.lower()

        if action not in ("approve", "deny", "discuss", "chat"):
            logger.warning(
                "claude_control.unknown_action",
                action=action,
                request_id=request_id,
            )
            return CommandResult(
                text=f"Unknown action: {action}",
                notify=False,
            )

        channel_id = ctx.message.channel_id

        if action == "discuss":
            # Deny with a message asking Claude Code to outline the plan.
            # Procedural, not a verdict on the plan (#793): approving the same
            # plan after the outline is a real approval.
            sent = await respond_to_control_request(
                request_id,
                False,
                action=action,
                channel_id=channel_id,
                deny_message=_DISCUSS_DENY_MESSAGE,
                rejects_plan=False,
                claim_owner=ctx.callback_query_id,
            )
            if not sent.sent or sent.status is ControlRequestStatus.CANCELLED:
                return _unsent_result(sent, request_id, action, channel_id=channel_id)
            retire_answered_keyboard(request_id)  # #1411
            session_id = sent.session_id

            # Arm the outline gate: ExitPlanMode is auto-denied until Claude
            # writes enough visible outline text (#570 retired the extra
            # time-based cooldown this used to arm).
            if session_id:
                mark_outline_pending(session_id)

            logger.info(
                "claude_control.sent",
                request_id=request_id,
                action=action,
                tool_name=sent.tool_name,  # #822
            )

            # Send feedback directly and store ref so post-outline approve/deny
            # can edit this message instead of creating a second one.
            ref = await ctx.executor.send(
                "📋 Asked Claude Code to outline the plan",
                notify=True,
            )
            if ref and session_id:
                _DISCUSS_FEEDBACK_REFS[session_id] = ref
                register_ephemeral_message(
                    ctx.message.channel_id, ctx.message.message_id, ref
                )
            return None

        if action == "chat":
            return await self._handle_chat(ctx, request_id)

        approved = action == "approve"

        # Handle synthetic discuss-approval buttons (post-outline Approve/Deny)
        if (session_id := synthetic_session(request_id)) is not None:
            # #685: classify + claim + resolve before acting, so a second tap
            # (e.g. Deny then Approve) can't re-apply — or flip — the verdict.
            owned, done = _claim_synthetic(ctx, request_id, action)
            if not owned:
                return done

            # Check if session is still alive — it may have ended
            # (context exhaustion) before the user clicked the button
            if not session_alive(session_id):
                logger.warning(
                    "claude_control.discuss_plan_session_ended",
                    session_id=session_id,
                )
                _DISCUSS_FEEDBACK_REFS.pop(session_id, None)
                return CommandResult(
                    text=_SESSION_ENDED_TEXT,
                    notify=True,
                )

            # Delete outline messages immediately on approve or deny
            await delete_outline_messages(session_id)

            if approved:
                approve_outline(session_id)
                logger.info(
                    "claude_control.discuss_plan_approved",
                    session_id=session_id,
                )
                action_text = plan_approved_feedback(session_id)
            else:
                clear_outline(session_id)
                logger.info(
                    "claude_control.discuss_plan_denied",
                    session_id=session_id,
                )
                action_text = "❌ Plan denied — send a follow-up message with feedback"

            # Edit the discuss feedback message instead of sending a new one
            existing_ref = _DISCUSS_FEEDBACK_REFS.pop(session_id, None)
            if existing_ref:
                try:
                    await ctx.executor.edit(existing_ref, action_text)
                    return None
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "claude_control.discuss_feedback_edit_failed",
                        session_id=session_id,
                        exc_info=True,
                    )
            # Fallback: send as new message if edit failed or no ref stored
            return CommandResult(
                text=action_text,
                notify=True,
                skip_reply=True,
            )

        # Grab the tool name before the write pops it
        tool_name = _REQUEST_TO_TOOL_NAME.get(request_id, "")

        # Send control response via the public API
        if not approved:
            deny_message = (
                _EXIT_PLAN_DENY_MESSAGE
                if tool_name == "ExitPlanMode"
                else _DENY_MESSAGE
            )
        else:
            deny_message = None
        sent = await respond_to_control_request(
            request_id,
            approved,
            action=action,
            channel_id=channel_id,
            deny_message=deny_message,
            claim_owner=ctx.callback_query_id,
        )
        if not sent.sent or sent.status is ControlRequestStatus.CANCELLED:
            # #685: never log claude_control.sent (or say "Approved") for a
            # tap that wrote nothing.
            return _unsent_result(sent, request_id, action, channel_id=channel_id)
        # #1411: the buttons go now, not with the CLI's next frame.
        retire_answered_keyboard(request_id)
        session_id = sent.session_id

        # Clear outline-pending state on explicit approve/deny
        had_outline = False
        if session_id:
            clear_outline(session_id)
            # Delete outline messages when ExitPlanMode is approved/denied.
            # Track whether outlines existed — if the callback originated from
            # an outline message (now deleted), we must skip replying to it.
            from ...runner_bridge import _OUTLINE_REGISTRY

            had_outline = session_id in _OUTLINE_REGISTRY
            await delete_outline_messages(session_id)
            # Try to edit the discuss feedback message for outline-flow
            # approve/deny (when outline was long enough to use real request_id
            # instead of da: prefix).
            existing_ref = _DISCUSS_FEEDBACK_REFS.pop(session_id, None)
            if existing_ref:
                action_text = (
                    plan_approved_feedback(session_id)
                    if approved
                    else "❌ Plan denied — send a follow-up message with feedback"
                )
                try:
                    await ctx.executor.edit(existing_ref, action_text)
                    logger.info(
                        "claude_control.sent",
                        request_id=request_id,
                        approved=approved,
                        tool_name=sent.tool_name,  # #822
                    )
                    return None
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "claude_control.discuss_feedback_edit_failed",
                        session_id=session_id,
                        exc_info=True,
                    )

        logger.info(
            "claude_control.sent",
            request_id=request_id,
            approved=approved,
            tool_name=sent.tool_name,  # #822
        )
        if approved and tool_name == "ExitPlanMode":
            # #383: a plan approval says so, not "permission request".
            feedback = "✅ Plan approved"
        else:
            feedback = (
                f"{'✅ Approved' if approved else '❌ Denied'} permission request"
            )

        return CommandResult(
            text=feedback,
            notify=True,
            skip_reply=had_outline,
        )

    async def _handle_chat(
        self, ctx: CommandContext, request_id: str
    ) -> CommandResult | None:
        """Handle 'Let's discuss' button on post-outline approval."""
        action_text = "💬 Let's discuss — type your feedback"

        # Synthetic da: prefix path (request already auto-denied)
        if (session_id := synthetic_session(request_id)) is not None:
            # #685: same claim-before-acting guard as the da: approve/deny.
            owned, done = _claim_synthetic(ctx, request_id, "chat")
            if not owned:
                return done

            if not session_alive(session_id):
                logger.warning(
                    "claude_control.discuss_plan_session_ended",
                    session_id=session_id,
                )
                _DISCUSS_FEEDBACK_REFS.pop(session_id, None)
                return CommandResult(
                    text=_SESSION_ENDED_TEXT,
                    notify=True,
                )

            await delete_outline_messages(session_id)
            clear_outline(session_id)
            logger.info(
                "claude_control.discuss_plan_chat",
                session_id=session_id,
            )

            existing_ref = _DISCUSS_FEEDBACK_REFS.pop(session_id, None)
            if existing_ref:
                try:
                    await ctx.executor.edit(existing_ref, action_text)
                    return None
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "claude_control.discuss_feedback_edit_failed",
                        session_id=session_id,
                        exc_info=True,
                    )
            return CommandResult(
                text=action_text,
                notify=True,
                skip_reply=True,
            )

        # Hold-open path (real request_id, control request still pending)
        sent = await respond_to_control_request(
            request_id,
            False,
            action="chat",
            channel_id=ctx.message.channel_id,
            deny_message=_CHAT_DENY_MESSAGE,
            rejects_plan=False,  # #793: wants to talk, not a rejection
            claim_owner=ctx.callback_query_id,
        )
        if not sent.sent or sent.status is ControlRequestStatus.CANCELLED:
            return _unsent_result(
                sent, request_id, "chat", channel_id=ctx.message.channel_id
            )
        retire_answered_keyboard(request_id)  # #1411
        session_id = sent.session_id

        if session_id:
            clear_outline(session_id)
            await delete_outline_messages(session_id)

        logger.info(
            "claude_control.sent",
            request_id=request_id,
            action="chat",
            tool_name=sent.tool_name,  # #822
        )

        existing_ref = (
            _DISCUSS_FEEDBACK_REFS.pop(session_id, None) if session_id else None
        )
        if existing_ref:
            try:
                await ctx.executor.edit(existing_ref, action_text)
                return None
            except Exception:  # noqa: BLE001
                logger.debug(
                    "claude_control.discuss_feedback_edit_failed",
                    session_id=session_id,
                    exc_info=True,
                )
        return CommandResult(
            text=action_text,
            notify=True,
            skip_reply=True,
        )


BACKEND: CommandBackend = ClaudeControlCommand()


_IA_TOASTS: dict[str, str] = {
    **_EARLY_TOASTS,
    "always": "Always allowed",
    # #963: Codex's acceptForSession / cancel.
    "session": "Allowed for session",
    "stop": "Stopped",
}
_ALWAYS_TEXT = (
    "✅ Approved — this exact command runs without asking for the rest of "
    "this conversation"
)
# ia actions answered here, not by Claude's approve/deny path:
# action -> (approved, reply text by responder engine, with a default).
_IA_EXTRA_ACTIONS: dict[str, tuple[bool, dict[str, str]]] = {
    "always": (
        True,
        {
            "": _ALWAYS_TEXT,
            "codex": "✅ Approved — saved to Codex's rules on this host, so"
            " matching requests run without asking",
        },
    ),
    "session": (
        True,
        # Only Codex offers it, and keeps it in its process (#1763).
        {"": "✅ Approved — Codex won't ask again for this until its session closes"},
    ),
    "stop": (
        False,
        {"": "🛑 Stopped — tell Codex what to do differently in your next message"},
    ),
}


class IaControlCommand(ClaudeControlCommand):
    """``ia:<action>:<request_id>`` — the engine-neutral approval buttons of
    a request registered with its own responder (#960; Antigravity's gate,
    #980; Codex app-server, #963). Same claim / toast / registry path as
    Claude's: the request's responder delivers the decision. ``always``
    approves and tells the responder to remember it (Antigravity: this
    command here; Codex: its host rule). ``session`` / ``stop`` are Codex's
    ``acceptForSession`` / ``cancel``."""

    id = "ia"
    description = "Handle engine-neutral approval buttons"
    # #1068: buttons only — never in the command menu, typed use is refused.
    callback_only = True

    @staticmethod
    def early_answer_toast(
        args_text: str,
        *,
        channel_id: int | None = None,
        claim_owner: str | None = None,
    ) -> str | None:
        return _early_toast(
            args_text, _IA_TOASTS, channel_id=channel_id, claim_owner=claim_owner
        )

    async def _handle(self, ctx: CommandContext) -> CommandResult | None:
        action, _, request_id = ctx.args_text.partition(":")
        action = action.lower()
        extra = _IA_EXTRA_ACTIONS.get(action)
        if extra is None or not request_id:
            return await super()._handle(ctx)
        approved, texts = extra
        responder = responder_for(request_id)
        engine = responder.engine if responder is not None else ""
        channel_id = ctx.message.channel_id
        sent = await respond(
            request_id,
            Decision(approved=approved, action=action),
            channel_id=channel_id,
            claim_owner=ctx.callback_query_id,
        )
        if not sent.sent or sent.status is ControlRequestStatus.CANCELLED:
            return _unsent_result(sent, request_id, action, channel_id=channel_id)
        retire_answered_keyboard(request_id)  # #1411
        logger.info(
            "claude_control.sent",
            request_id=request_id,
            approved=approved,
            action=action,
            tool_name=sent.tool_name,
        )
        return CommandResult(text=texts.get(engine, texts[""]), notify=True)


IA_BACKEND: CommandBackend = IaControlCommand()
