"""#1738: hold a card's cancel button around a tap on its answer buttons.

Answering a card shrinks its keyboard to the cancel button, which can land
where Approve was, so the second of two quick taps cancelled the run. The
button is held for :data:`TAP_GUARD_S` after the tap, and again from the
moment the tapped buttons are gone: in a busy group that edit is paced and
lands seconds later. Between the two the card still shows the old buttons, so
a cancel tap there is meant. A typed ``/cancel`` never asks.

#1833 / #1817: the same tap can land on the buttons of the *next* request or
question, which nobody has read yet. :func:`new_request_tapped` refuses an
answer to anything but what was just answered, for the same time. Buttons
that change without a tap (the engine withdrew the request, or it was answered
by typing) hold the card in the same way.

Every hold compares when a tap or message *arrived* with what was on the screen
then, never when Untether got round to it: a busy chat can put seconds between
the two (#1818).
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..interactive.buttons import CONTROL_CALLBACK_PREFIXES
from ..interactive.questions import (
    get_ask_question_flow_by_id,
    open_question_text,
    questions_behind,
)

if TYPE_CHECKING:
    from .api_models import Message

__all__ = [
    "NEW_REQUEST_TOAST",
    "TAP_GUARD_S",
    "buttons_replaced",
    "just_tapped",
    "new_request_tapped",
    "note_buttons_sent",
    "note_card_tapped",
]

TAP_GUARD_S = 2.0
NEW_REQUEST_TOAST = "That's a new request: check it, then tap again."
# How long a tap waits for its buttons to go (a paced group edit takes a few
# seconds); this also bounds the state when that edit fails.
_FORGET_S = 60.0


@dataclass(slots=True)
class _Tap:
    held_from: float
    data: str | None
    holds: tuple[int, ...]
    gone: bool = False
    # The whole message went, so any message in the chat may have moved.
    deleted: bool = False


_RECENT_TAPS: dict[tuple[int, int], _Tap] = {}


@dataclass(slots=True)
class _Card:
    """What a message's buttons answer now, and what they last answered."""

    answers: str
    # The request of its buttons, else the last question it showed.
    about: tuple[str, int | None] | None = None
    left: str = ""
    left_at: float = float("-inf")
    deleted: bool = False
    # Its forum topic: a delete moves nothing in another one (#1935).
    thread_id: int | None = None


_CARDS: dict[tuple[int, int], _Card] = {}
_CARDS_MAX = 512
# When each question was first on the screen (a send or an edit with its buttons
# that Telegram has taken), by request id and question index.
_FIRST_SHOWN: dict[tuple[str, int | None], float] = {}
# Messages about a request that have no button of it: a push, a reminder, a
# reply that asks for the answer. (chat, message) -> (request id, question
# index, None for an approval).
_NOTICES: dict[tuple[int, int], tuple[str, int | None]] = {}
_ANSWER_PREFIXES = (*CONTROL_CALLBACK_PREFIXES, "agy_plan:")


def _arrived_within(arrived: float, since: float, *, same: bool = False) -> bool:
    """In the hold after *since*. A tap from well before it saw the old screen
    (Telegram's answer to an edit trails the edit a little), unless it is on a
    new button of that ``same`` message: then the edit's answer was late."""
    return (same or arrived - since >= -TAP_GUARD_S) and arrived - since < TAP_GUARD_S


def note_card_tapped(
    chat_id: int,
    message_id: int,
    data: str | None,
    *,
    card_id: int | None = None,
    arrived: float | None = None,
) -> None:
    """Any tap on an answer button counts, also one that answers nothing.
    ``card_id``: the progress card a plan outline replies to. The outline is
    deleted once answered, so that card can move up under the finger."""
    now = time.monotonic()
    for key in [k for k, t in _RECENT_TAPS.items() if now - t.held_from >= _FORGET_S]:
        del _RECENT_TAPS[key]
    before = _RECENT_TAPS.get((chat_id, message_id))
    _RECENT_TAPS[(chat_id, message_id)] = _Tap(
        held_from=now if arrived is None else arrived,
        data=data,
        holds=(message_id,) if card_id is None else (message_id, card_id),
        # A late tap on buttons already gone must not wait for the next edit.
        gone=before is not None and before.gone and before.data == data,
    )


def note_buttons_sent(
    chat_id: int,
    message_id: int,
    reply_markup: Any,
    *,
    text: str = "",
    deleted: bool = False,
    message: Message | None = None,
) -> None:
    """Telegram has taken a send, an edit or a delete of this message (and
    answered with *message*)."""
    rows = (reply_markup or {}).get("inline_keyboard") or []
    data = [button.get("callback_data") or "" for row in rows for button in row]
    _note_card(chat_id, message_id, data, text=text, deleted=deleted)
    if message is not None and message.is_topic_message:
        card = _CARDS.get((chat_id, message_id))
        if card is not None:
            card.thread_id = message.message_thread_id
    tap = _RECENT_TAPS.get((chat_id, message_id))
    if tap is None or tap.data in data:
        return
    # A delete counts by itself: the buttons can have gone well before it.
    if tap.deleted or (tap.gone and not deleted):
        return
    now = time.monotonic()
    tap.gone = True
    tap.deleted = deleted
    if now - tap.held_from < _FORGET_S:
        tap.held_from = now


def _note_card(
    chat_id: int, message_id: int, data: list[str], *, text: str, deleted: bool
) -> None:
    now = time.monotonic()
    shown = next((_answers(d) for d in data if d.startswith(_ANSWER_PREFIXES)), "")
    about = _about(shown) if shown else None
    question = about is not None and about[1] is not None
    readable: list[tuple[str, int | None]] = []
    if about is not None and question:
        readable = [about]
    elif about is not None and text:
        # A question can wait on the card behind an approval, without buttons.
        readable = [*questions_behind(about[0], text)]
    for asked in readable:
        _FIRST_SHOWN.setdefault(asked, now)
        _trim(_FIRST_SHOWN)
    card = _CARDS.get((chat_id, message_id))
    if card is None:
        if shown:
            _CARDS[(chat_id, message_id)] = _Card(shown, about)
    else:
        if card.answers != shown or (deleted and not card.deleted):
            if shown or (card.about is not None and card.about[1] is None):
                card.about = about  # an approval that is over is nothing
            card.left, card.left_at = card.answers or card.left, now
            card.answers, card.deleted = shown, deleted
        elif question:
            card.about = about  # the same buttons, on the next question
    while len(_CARDS) > _CARDS_MAX:
        # The oldest one without buttons, else the oldest.
        spent = (key for key, c in _CARDS.items() if not c.answers)
        del _CARDS[next(spent, next(iter(_CARDS)))]


def _trim(store: dict[Any, Any]) -> None:
    while len(store) > _CARDS_MAX:
        del store[next(iter(store))]


def _answers(data: str | None) -> str:
    """What a button's callback data answers: the request id, and for a
    question button its question number (``q0:<id>``)."""
    parts = (data or "").split(":")
    return ":".join(parts[3 if parts[:2] == ["aq", "opt"] else 2 :])


def new_request_tapped(
    chat_id: int,
    message_id: int,
    data: str | None,
    *,
    arrived: float | None = None,
    thread_id: int | None = None,
) -> bool:
    """This tap (in topic *thread_id*) would answer a request that only just
    took the place of the one answered a moment ago. Refuse it, and don't note
    it: noting it would hold the card again on every tap."""
    now = time.monotonic()
    arrived = now if arrived is None else arrived
    held = False
    for (chat, tapped), tap in _RECENT_TAPS.items():
        if chat != chat_id or _answers(tap.data) == _answers(data):
            continue
        if tapped == message_id and not tap.gone and now - tap.held_from < _FORGET_S:
            # The new buttons beat Telegram's reply to our edit: count from now.
            tap.gone, tap.held_from = True, arrived
        gone = _CARDS.get((chat, tapped))
        elsewhere = gone is not None and gone.thread_id != thread_id
        if (
            message_id in tap.holds or (tap.deleted and not elsewhere)
        ) and _arrived_within(arrived, tap.held_from, same=tapped == message_id):
            held = True
    return held or any(
        chat == chat_id
        and (shown_on == message_id or (card.deleted and card.thread_id == thread_id))
        and card.left != _answers(data)
        and _arrived_within(arrived, card.left_at, same=shown_on == message_id)
        for (chat, shown_on), card in _CARDS.items()
    )


def _about(answers: str) -> tuple[str, int | None]:
    """(request id, question index) of a button; the index is None on an
    approval. A question without options has an approval's buttons."""
    match = re.fullmatch(r"q(\d+):(.+)", answers)
    return (match[2], int(match[1])) if match is not None else asked_by(answers)


def asked_by(request_id: str) -> tuple[str, int | None]:
    """*request_id* and the index of the question it is on now, None when it
    asks no question."""
    flow = get_ask_question_flow_by_id(request_id)
    if flow is not None:
        return request_id, flow.current_index
    return request_id, 0 if open_question_text(request_id) else None


@dataclass(frozen=True, slots=True)
class About:
    """What a message in the chat is about (#1817)."""

    request_id: str
    question: int | None
    # A push or the like: no buttons, and its text needn't show the question.
    notice: bool = False
    # When it began to show this, if it showed something else before.
    changed_at: float = float("-inf")


def note_notice(
    chat_id: int, message_id: int, request_id: str, question: int | None
) -> None:
    """Record what a message without buttons of its own is about."""
    _NOTICES[(chat_id, message_id)] = (request_id, question)
    _trim(_NOTICES)


def forget_notice(chat_id: int, message_id: int) -> None:
    _NOTICES.pop((chat_id, message_id), None)


def message_about(chat_id: int, message_id: int) -> About | None:
    """What a message is about: the request its buttons answer now, else the
    question they last answered (an approval that is over is nothing)."""
    if (noted := _NOTICES.get((chat_id, message_id))) is not None:
        return About(*noted, notice=True)
    card = _CARDS.get((chat_id, message_id))
    if card is None or card.about is None:
        return None
    return About(*card.about, changed_at=card.left_at)


def buttons_replaced(chat_id: int, message_id: int, data: str) -> bool:
    """The message has been sent or edited since, without the buttons of *data*.
    False for one that isn't known (from before a restart)."""
    card = _CARDS.get((chat_id, message_id))
    return card is not None and card.answers != _answers(data)


def first_shown(request_id: str, question: int) -> float | None:
    """When the question was first on the screen, None if it hasn't been (or
    that isn't known)."""
    return _FIRST_SHOWN.get((request_id, question))


def just_tapped(chat_id: int, message_id: int, *, arrived: float | None = None) -> bool:
    arrived = time.monotonic() if arrived is None else arrived
    return any(
        chat == chat_id
        and message_id in tap.holds
        and _arrived_within(arrived, tap.held_from)
        for (chat, _), tap in _RECENT_TAPS.items()
    ) or (
        (card := _CARDS.get((chat_id, message_id))) is not None
        and _arrived_within(arrived, card.left_at)
    )
