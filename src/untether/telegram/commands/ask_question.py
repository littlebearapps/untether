"""Command backend for AskUserQuestion option button callbacks."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from ...commands import CommandBackend, CommandContext, CommandResult
from ...interactive.registry import request_stopping
from ...logging import get_logger
from ...transport import MessageRef, RenderedMessage, SendOptions, Transport

if TYPE_CHECKING:
    from ...interactive.questions import AskTap
    from ...runners.claude import AskQuestionState

logger = get_logger(__name__)

_EARLY_TOASTS: dict[str, str] = {
    "opt": "Selected",
    "other": "Type your reply...",
}

# #698: shown for a tap that lands after the flow was answered and torn down.
_ALREADY_ANSWERED_TOAST = "Already answered"
# #684: shown when the CLI withdrew the question (control_cancel_request).
_NO_LONGER_NEEDED_TOAST = "No longer needed"


ALL_ANSWERED = "✅ All questions answered"

ANSWERS_NOT_SENT = (
    "\N{CROSS MARK} Failed to send answers \N{EM DASH} the session may have ended."
    " Send your answer as a normal message."
)

# #1817: a button from before an upgrade doesn't say which question it answers.
_OLD_BUTTON_TOAST = "Out-of-date button: type your answer instead"


def _stale_toast(tap: AskTap) -> str:
    return _OLD_BUTTON_TOAST if tap.question is None else _ALREADY_ANSWERED_TOAST


def _resolved_toast(outcome: str) -> str:
    return (
        _NO_LONGER_NEEDED_TOAST if outcome == "cancelled" else _ALREADY_ANSWERED_TOAST
    )


async def send_next_ask_question_message(
    transport: Transport,
    *,
    chat_id: int,
    user_msg_id: int,
    thread_id: int | None,
    flow: AskQuestionState,
    notify: bool = True,
) -> None:
    """Send the next question in a multi-question AskUserQuestion flow.

    Used by the text-reply continuation path (after the user clicks "Other"
    and types an answer). The callback-button path edits the existing message
    in-place via ``ctx.executor.edit`` instead.

    Regression: prior to #488 the loop dispatcher constructed the
    ``RenderedMessage`` correctly but passed it to ``send_plain`` which
    expects a ``str``, causing a ``TypeError`` and crashing the whole
    Untether process.
    """
    from ...interactive.questions import get_ask_question_flow_by_id
    from ...runner_bridge import (
        QUESTION_CLOSED,
        QUESTION_NOTED,
        close_question_messages,
        note_question_message,
    )
    from ...runners.claude import format_question_message, get_question_option_buttons

    if flow.current_index >= len(flow.questions):
        return  # answered before this task got to run
    # #713: this message is sent with parse_mode="HTML", so the agent-authored
    # question text must be escaped or a stray `<svg>` fails the whole send.
    msg_text = format_question_message(flow, escape_html=True)
    buttons = get_question_option_buttons(flow)
    asked = flow.current_index
    ref = await transport.send(
        channel_id=chat_id,
        message=RenderedMessage(
            text=msg_text,
            extra={
                "parse_mode": "HTML",
                "reply_markup": {"inline_keyboard": buttons},
            },
        ),
        options=SendOptions(
            reply_to=MessageRef(channel_id=chat_id, message_id=user_msg_id),
            notify=notify,
            thread_id=thread_id,
        ),
    )
    if ref is not None:
        note_question_message(flow.request_id, transport, ref, msg_text)
        # The question can end while its message is on the way.
        if flow.current_index != asked:
            await close_question_messages(flow.request_id, QUESTION_NOTED)
        elif get_ask_question_flow_by_id(flow.request_id) is not flow:
            await close_question_messages(flow.request_id, QUESTION_CLOSED)


async def take_typed_answer(
    flow: AskQuestionState,
    text: str,
    *,
    at: float | None = None,
    reply_to: MessageRef | None = None,
) -> bool | None:
    """#1818: a typed message answers the question *flow* is on. None: more
    questions are left and the caller sends the next one
    (:func:`send_next_ask_question_message`); else whether the answers reached
    the agent. The answer is recorded before the first await. ``at``: when
    the message arrived; ``reply_to``: that message."""
    from ...interactive.questions import (
        answer_ask_question_with_options,
        format_question_message,
        get_question_option_buttons,
        record_ask_answer,
    )
    from ...runner_bridge import (
        QUESTION_NOTED,
        advance_ask_action_model,
        close_question_messages,
    )

    request_id = flow.request_id
    more = record_ask_answer(flow, text, at=at)
    if more:
        # #1817: the card moves on too, or it keeps the answered question's
        # buttons.
        advance_ask_action_model(
            request_id,
            title=format_question_message(flow),
            buttons=get_question_option_buttons(flow),
        )
        await close_question_messages(request_id, QUESTION_NOTED)
        return None
    return await _submit_answers(
        request_id, answer_ask_question_with_options, reply_to=reply_to
    )


async def _submit_answers(
    request_id: str,
    submit: Callable[[str], Awaitable[bool]],
    *,
    reply_to: MessageRef | None,
) -> bool:
    """Send a finished flow's answers, then say on its cards what came of it.
    ``reply_to``: what a notice that the agent never read them replies to."""
    from ...interactive.questions import (
        ask_flow_is_secret,
        get_ask_question_flow_by_id,
    )
    from ...interactive.registry import _REQUEST_TO_SESSION, responder_for
    from ...runner_bridge import (
        QUESTION_DONE,
        QUESTION_NOT_SENT,
        SECRET_NOT_SENT,
        advance_ask_action_model,
        clear_ask_action_model,
        close_question_messages,
        register_followup_anchor,
        settle_followup_anchor,
    )

    # #709: drop the keyboard from the MODEL before the await, so a heartbeat
    # landing mid-teardown can't repaint the answered question's buttons. This
    # is the model-side half of the #550 keyboard strip, and it narrows #698's
    # race window.
    advance_ask_action_model(request_id, title=None, buttons=None)
    secret = ask_flow_is_secret(request_id)
    flow, asker = get_ask_question_flow_by_id(request_id), responder_for(request_id)
    steer_uuid = flow.steer_uuid if flow is not None else None
    if steer_uuid and asker is not None and reply_to is not None:
        # #1876: as for ``/steer``, so a turn that ends first says so.
        register_followup_anchor(
            steer_uuid,
            session_id=_REQUEST_TO_SESSION.get(request_id, "").rpartition(":")[2],
            reply_to=reply_to,
            placeholder=None,
            in_flight=True,
            engine=asker.engine,
        )
    sent = False
    try:
        sent = await submit(request_id)
    finally:
        if steer_uuid:
            settle_followup_anchor(steer_uuid, written=sent)
    not_sent = SECRET_NOT_SENT if secret else QUESTION_NOT_SENT
    advance_ask_action_model(
        request_id, title=ALL_ANSWERED if sent else not_sent, buttons=None
    )
    clear_ask_action_model(request_id)
    await close_question_messages(request_id, QUESTION_DONE if sent else not_sent)
    return sent


class AskQuestionCommand:
    """Command backend for AskUserQuestion option selection."""

    id = "aq"
    description = "Handle AskUserQuestion option buttons"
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
        from ...interactive.questions import (
            ask_flow_for_callback,
            ask_tap_is_current,
            claim_question,
            parse_ask_callback,
            tap_holding,
        )
        from ...runners.claude import recently_resolved_ask_flow

        tap = parse_ask_callback(args_text)
        if tap.request_id and request_stopping(tap.request_id):
            return _NO_LONGER_NEEDED_TOAST  # #1850: its run is being cancelled
        # #698: the early answer fires before `handle` runs, so this toast is
        # the only feedback a late tap on an already-answered keyboard gets.
        # Don't tell the user "Selected" for a tap that will do nothing.
        # #715: both lookups are channel-scoped. Unscoped, a chat with no
        # outstanding question would see another chat's live flow and toast
        # "Selected" for a tap that `handle` then rejects.
        flow = ask_flow_for_callback(args_text, channel_id)
        if flow is None:
            resolved = recently_resolved_ask_flow(channel_id=channel_id)
            if resolved is not None:
                return _resolved_toast(resolved[1])
        elif not ask_tap_is_current(tap, flow):
            return _stale_toast(tap)
        elif claim_owner is not None and (
            not claim_question(flow, claim_owner)
            if tap.action == "opt"
            else tap_holding(flow)
        ):
            return _ALREADY_ANSWERED_TOAST  # #1922: another tap came first
        return _EARLY_TOASTS.get(tap.action)

    @staticmethod
    def release_early_claim(owner: str) -> None:
        from ...interactive.questions import release_question

        release_question(owner)

    async def handle(self, ctx: CommandContext) -> CommandResult | None:
        from ...interactive.questions import (
            ask_flow_for_callback,
            ask_flow_is_secret,
            ask_tap_is_current,
            await_typed_answer,
            parse_ask_callback,
            record_ask_answer,
            tap_holding,
        )
        from ...runner_bridge import (
            QUESTION_NOTED,
            SECRET_NOT_SENT,
            advance_ask_action_model,
            close_question_messages,
        )
        from ...runners.claude import (
            answer_ask_question_with_options,
            format_question_message,
            get_question_option_buttons,
            recently_resolved_ask_flow,
        )

        tap = parse_ask_callback(ctx.args_text)
        action, option_idx_str = tap.action, tap.option
        if tap.request_id and request_stopping(tap.request_id):
            logger.info("ask_question.run_stopping", request_id=tap.request_id)
            return None  # the early toast said so

        # #715: scope the lookup to the chat the tap came from. The resolver
        # returns the FIRST flow in the registry when unscoped, so with two
        # concurrent AskUserQuestion flows a tap in chat B was answered
        # against whichever iterated first — silently recording B's option
        # index as A's answer, because the callback data (`aq:opt:N`) is
        # positional and so never fails. #698 already channel-scoped the
        # sibling `recently_answered_ask_flow` lookup for exactly this
        # reason; the live-flow lookup one line up was left unscoped.
        # #1274: a tap names its request in the callback data, so a forum
        # topic's tap can't answer another topic's question in the same chat.
        channel_id = ctx.message.channel_id
        flow = ask_flow_for_callback(ctx.args_text, channel_id)
        if flow is None:
            # #698: an option tap that lost the race against the (async, outbox-
            # queued) keyboard strip is an expected user race, not an unexplained
            # missing flow — INFO, and say something true.
            resolved = recently_resolved_ask_flow(channel_id=channel_id)
            if resolved is not None:
                answered, outcome = resolved
                logger.info(
                    "ask_question.flow_already_answered",
                    action=action,
                    request_id=answered,
                    outcome=outcome,
                )
                return CommandResult(text=_resolved_toast(outcome), notify=False)
            logger.warning("ask_question.flow_missing", action=action)
            return CommandResult(text="No active question", notify=False)

        if not ask_tap_is_current(tap, flow) or (
            tap_holding(flow) not in (None, ctx.callback_query_id)
        ):
            # #1817: this question is answered; the early toast said so.
            logger.info(
                "ask_question.stale_tap",
                action=action,
                request_id=flow.request_id,
                question=tap.question,
                current=flow.current_index,
            )
            return None

        if action == "opt":
            # Option selected: "opt:N"
            option_idx_str = option_idx_str or "0"
            try:
                option_idx = int(option_idx_str)
            except ValueError:
                logger.warning(
                    "ask_question.option_parse_failed",
                    request_id=flow.request_id,
                    raw_value=option_idx_str,
                )
                return CommandResult(
                    text=(
                        "That option is no longer valid \N{EM DASH} tap"
                        " another, or reply with your answer."
                    ),
                    notify=True,
                )

            # #710: read the current question only after bounds-checking it.
            # The index is incremented below and separated from the flow
            # teardown by an `await`, so two callbacks racing that window left
            # the second one indexing past the end — an ERROR-level traceback
            # (`callback.failed`, a signature the issue watcher auto-files on)
            # plus a failure toast, for an action that in fact succeeded.
            # Treat out-of-range as the already-answered case so both
            # orderings of a double-tap produce the same truthful outcome.
            if flow.current_index >= len(flow.questions):
                logger.info(
                    "ask_question.flow_already_answered",
                    action=action,
                    request_id=flow.request_id,
                )
                return CommandResult(text=_ALREADY_ANSWERED_TOAST, notify=False)

            # Get the selected option label
            current_q = flow.questions[flow.current_index]
            options = current_q.get("options", [])
            if 0 <= option_idx < len(options):
                selected_label = options[option_idx].get(
                    "label", f"Option {option_idx + 1}"
                )
            else:
                selected_label = f"Option {option_idx + 1}"

            if record_ask_answer(flow, selected_label, at=ctx.received_at):
                # Render next question by editing the message.
                # #713: the same question needs two different encodings. The
                # model title is rendered through render_markdown (which
                # escapes tags itself), so it takes the RAW text; the edit
                # below is parse_mode="HTML", so it takes the escaped text.
                # Passing the escaped string to both would double-escape and
                # show the user a literal `&lt;svg&gt;` on the next heartbeat.
                msg_text = format_question_message(flow)
                msg_html = format_question_message(flow, escape_html=True)
                buttons = get_question_option_buttons(flow)
                # #709: advance the MODEL first. The edit below is what the
                # user sees immediately; without this the next 30s heartbeat
                # re-renders from the tracker's intercept-time title and
                # keyboard and clobbers it, showing Q1's text and Q1's option
                # labels while Q2 is outstanding. Updating the model makes
                # that re-render a no-op instead of a regression.
                if not advance_ask_action_model(
                    flow.request_id, title=msg_text, buttons=buttons
                ):
                    logger.debug(
                        "ask_question.model_not_tracked",
                        request_id=flow.request_id,
                    )
                msg = RenderedMessage(
                    text=msg_html,
                    extra={
                        "parse_mode": "HTML",
                        "reply_markup": {"inline_keyboard": buttons},
                    },
                )
                await close_question_messages(
                    flow.request_id,
                    QUESTION_NOTED,
                    keep=ctx.message,
                    keep_text=msg_html,
                )
                await ctx.executor.edit(ctx.message, msg)
                return None
            else:
                # All questions answered — send structured response.
                is_secret = ask_flow_is_secret(flow.request_id)
                success = await _submit_answers(
                    flow.request_id,
                    answer_ask_question_with_options,
                    reply_to=ctx.message,
                )
                if success:
                    # Strip the inline keyboard from the final question message
                    # so the user can no longer click buttons that would fire
                    # `ask_question.flow_missing` warnings. We use a short
                    # completion text because `flow.current_index` is now past
                    # the end of `flow.questions` (so `format_question_message`
                    # would IndexError) and `MessageRef` does not carry the
                    # original text.
                    cleared = RenderedMessage(
                        text=ALL_ANSWERED,
                        extra={
                            "parse_mode": "HTML",
                            "reply_markup": {"inline_keyboard": []},
                        },
                    )
                    try:
                        await ctx.executor.edit(ctx.message, cleared)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "ask_question.keyboard_clear_failed",
                            request_id=flow.request_id,
                            error=str(exc),
                        )

                    # #965 D5: an earlier typed answer to a secret question
                    # (Codex ``isSecret``) is never echoed.
                    secret = {q["question"] for q in flow.questions if q.get("secret")}
                    answer_lines = []
                    for question, answer in flow.answers.items():
                        shown = "(hidden)" if question in secret else answer
                        answer_lines.append(f"Q: {question}\nA: {shown}")
                    answers_summary = "\n\n".join(answer_lines)
                    return CommandResult(
                        text=f"Answers sent:\n\n{answers_summary}",
                        notify=True,
                    )
                return CommandResult(
                    text=SECRET_NOT_SENT if is_secret else ANSWERS_NOT_SENT,
                    notify=True,
                )

        elif action == "other":
            # "Other" clicked — switch to text input mode
            await_typed_answer(flow, ctx.message.sender_id)
            return CommandResult(
                text="Type your answer as a reply...",
                notify=False,
            )

        return None


BACKEND: CommandBackend = AskQuestionCommand()
