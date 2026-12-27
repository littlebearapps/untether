"""Opt-in "only the originator can approve" for multi-user chats (#388).

With ``[transports.telegram] approval_originator_only = true``, a Claude
approval button (``claude_control:``, incl. the orphan-approval surface) or an
AskUserQuestion answer (``aq:`` buttons and typed replies), or an Antigravity
plan card (``agy_plan:``, #981) is accepted only
from the Telegram user whose message started the run. Runs with no human
originator — cron, webhook, ``/at`` and loop fires — stay answerable by any
allowed user. Off by default: every allowed user can answer, as before.

The run's originator is looked up from the triggering message: the loop notes
``(chat_id, message_id) -> sender_id`` for every allowed incoming message and
``_run_engine`` sets the run's sender contextvar from it, which the Claude
runner records against each pending request (``control_request_originator``).
"""

from __future__ import annotations

import sys
from collections import OrderedDict
from typing import TYPE_CHECKING

from ..arrival_mode import stricter_than_turn
from ..interactive.buttons import APPROVAL_COMMAND_IDS
from ..interactive.questions import (
    ask_flow_for_callback,
    get_ask_question_flow_by_id,
)
from ..interactive.registry import (
    _REQUEST_TO_SESSION,
    _REQUEST_TO_THREAD,
    control_request_originator,
    responder_for,
)
from ..live_sessions import steer_backend
from ..logging import get_logger
from . import settings_barrier

if TYPE_CHECKING:
    from .bridge import TelegramBridgeConfig

logger = get_logger(__name__)

__all__ = [
    "APPROVER_COMMAND_IDS",
    "NOT_APPROVER_TEXT",
    "NOT_ORIGINATOR_TEXT",
    "answer_refusal",
    "callback_originator_mismatch",
    "message_sender",
    "mode_refusal",
    "note_message_sender",
    "request_originator_mismatch",
    "settings_refusal",
]

NOT_ORIGINATOR_TEXT = "Only the person who started this run can answer this."

# #1133: with `approver_user_ids` set, only those users may tap these
# (approvals, AskUserQuestion answers, Antigravity plan cards) or type an
# AskUserQuestion answer, whoever started the run, cron/webhook/`/at` too.
NOT_APPROVER_TEXT = "Only approvers can answer this."
APPROVER_COMMAND_IDS: frozenset[str] = APPROVAL_COMMAND_IDS | {"aq", "agy_plan"}

# A toast too, so at most 200 characters.
MODE_CHANGED_TEXT = (
    "The permission mode is now {}, stricter than this run's, so your answer wasn't"
    " sent. /cancel or /new, then a new message, starts again in that mode."
)

_SENDERS: OrderedDict[tuple[int, int], int] = OrderedDict()
_SENDERS_MAX = 4096


def note_message_sender(chat_id: int, message_id: int, sender_id: int | None) -> None:
    """Remember who sent an incoming message (bounded, oldest evicted)."""
    if sender_id is None:
        return
    key = (chat_id, message_id)
    _SENDERS[key] = sender_id
    _SENDERS.move_to_end(key)
    while len(_SENDERS) > _SENDERS_MAX:
        _SENDERS.popitem(last=False)


def message_sender(chat_id: int, message_id: int) -> int | None:
    """The sender of an incoming message, or None (a bot message — e.g. a
    cron/webhook announcement — or one evicted from the window)."""
    return _SENDERS.get((chat_id, message_id))


def request_originator_mismatch(request_id: str, sender_id: int | None) -> int | None:
    """The originator of a pending request when *sender_id* is someone else,
    else None (same user, or no human originator)."""
    originator = control_request_originator(request_id)
    if originator is None or originator == sender_id:
        return None
    return originator


def answer_refusal(
    cfg: TelegramBridgeConfig, request_id: str, *, chat_id: int, sender_id: int | None
) -> str | None:
    """What to tell *sender_id* when their message may not answer *request_id*,
    else None: typed text, or a steer that would be the answer (#1850)."""
    if cfg.approver_user_ids and sender_id not in cfg.approver_user_ids:
        # #1133: with approver_user_ids set, only approvers.
        logger.warning(
            "ask_user_question.not_approver",
            chat_id=chat_id,
            request_id=request_id,
            sender_id=sender_id,
        )
        return NOT_APPROVER_TEXT
    # #388: with approval_originator_only on, only the user who started the
    # run may answer its question.
    if not cfg.approval_originator_only:
        return None
    originator = request_originator_mismatch(request_id, sender_id)
    if originator is None:
        return None
    logger.warning(
        "ask_user_question.not_originator",
        chat_id=chat_id,
        request_id=request_id,
        sender_id=sender_id,
        originator_id=originator,
    )
    return NOT_ORIGINATOR_TEXT


def settings_refusal(chat_id: int, message_id: int = sys.maxsize) -> str | None:
    """#1850: the same once the wait for the settings commands sent before the
    message (default: a tap, all there are) has run out: the mode isn't known."""
    if not settings_barrier.pending_before(chat_id, message_id):
        return None
    return settings_barrier.NOT_LANDED.format("your answer wasn't sent")


def mode_refusal(
    request_id: str, *, chat_id: int, message_id: int | None = None
) -> str | None:
    """#1850: what to say when an answer to *request_id* can't go into the turn
    that waits for it, because the chat has become stricter than that turn, or
    the message was sent in a stricter mode; else None. Only for a question
    whose answer is steered in: like any steer (#1824, #1869), but the turn
    would wait on, so the answer isn't queued behind it."""
    flow = get_ask_question_flow_by_id(request_id)
    asker = responder_for(request_id)
    if flow is None or flow.steer_uuid is None or asker is None:
        return None
    session = _REQUEST_TO_SESSION.get(request_id, "").rpartition(":")[2]
    backend = steer_backend(asker.engine)
    turn = backend.get(session) if backend is not None else None
    if turn is None:
        return None
    mode = stricter_than_turn(
        chat_id,
        _REQUEST_TO_THREAD.get(request_id),
        asker.engine,
        turn.spawn_options,
        message_id,
    )
    if mode is None:
        return None
    logger.info("ask_user_question.stricter_mode", chat_id=chat_id, mode=mode)
    return MODE_CHANGED_TEXT.format(mode)


def callback_originator_mismatch(
    command_id: str, args_text: str, chat_id: int, sender_id: int | None
) -> tuple[str, int] | None:
    """``(request_id, originator)`` when a ``claude_control`` / ``ia`` /
    ``aq`` tap comes from someone other than the run's originator, else
    None. ``ia`` (#960) is the engine-neutral approval prefix: checked the
    same way, by the request id in its callback data."""
    if command_id in APPROVAL_COMMAND_IDS:
        _action, _, request_id = (args_text or "").partition(":")
    elif command_id == "agy_plan":
        # #981: an Antigravity plan card records the plan run's originator.
        from ..utils import antigravity_plan

        _action, _, request_id = (args_text or "").partition(":")
        originator = antigravity_plan.originator(request_id) if request_id else None
        if originator is None or originator == sender_id:
            return None
        return request_id, originator
    elif command_id == "aq":
        flow = ask_flow_for_callback(args_text, chat_id)
        if flow is None:
            return None
        request_id = flow.request_id
    else:
        return None
    if not request_id:
        return None
    originator = request_originator_mismatch(request_id, sender_id)
    if originator is None:
        return None
    return request_id, originator
