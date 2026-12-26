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
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from ..interactive.buttons import CONTROL_CALLBACK_PREFIXES

__all__ = [
    "NEW_REQUEST_TOAST",
    "TAP_GUARD_S",
    "just_tapped",
    "new_request_tapped",
    "note_buttons_sent",
    "note_card_tapped",
    "text_was_for_another",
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
    since: float
    left: str = ""
    left_at: float = float("-inf")
    deleted: bool = False


_CARDS: dict[tuple[int, int], _Card] = {}
_CARDS_MAX = 512
_ANSWER_PREFIXES = (*CONTROL_CALLBACK_PREFIXES, "agy_plan:")


def note_card_tapped(
    chat_id: int, message_id: int, data: str | None, *, card_id: int | None = None
) -> None:
    """Any tap on an answer button counts, also one that answers nothing.
    ``card_id``: the progress card a plan outline replies to. The outline is
    deleted once answered, so that card can move up under the finger."""
    now = time.monotonic()
    for key in [k for k, t in _RECENT_TAPS.items() if now - t.held_from >= _FORGET_S]:
        del _RECENT_TAPS[key]
    before = _RECENT_TAPS.get((chat_id, message_id))
    _RECENT_TAPS[(chat_id, message_id)] = _Tap(
        held_from=now,
        data=data,
        holds=(message_id,) if card_id is None else (message_id, card_id),
        # A late tap on buttons already gone must not wait for the next edit.
        gone=before is not None and before.gone and before.data == data,
    )


def note_buttons_sent(
    chat_id: int, message_id: int, reply_markup: Any, *, deleted: bool = False
) -> None:
    """Telegram has taken a send, an edit or a delete of this message."""
    rows = (reply_markup or {}).get("inline_keyboard") or []
    data = [button.get("callback_data") or "" for row in rows for button in row]
    _note_card(chat_id, message_id, data, deleted=deleted)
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
    chat_id: int, message_id: int, data: list[str], *, deleted: bool
) -> None:
    now = time.monotonic()
    shown = next((_answers(d) for d in data if d.startswith(_ANSWER_PREFIXES)), "")
    card = _CARDS.get((chat_id, message_id))
    if card is None:
        if shown:
            _CARDS[(chat_id, message_id)] = _Card(shown, since=now)
    elif card.answers != shown or (deleted and not card.deleted):
        card.left, card.left_at = card.answers or card.left, now
        card.answers, card.since, card.deleted = shown, now, deleted
    while len(_CARDS) > _CARDS_MAX:
        # The oldest one without buttons, else the oldest.
        spent = (key for key, c in _CARDS.items() if not c.answers)
        del _CARDS[next(spent, next(iter(_CARDS)))]


def _answers(data: str | None) -> str:
    """What a button's callback data answers: the request id, and for a
    question button its question number (``q0:<id>``)."""
    parts = (data or "").split(":")
    return ":".join(parts[3 if parts[:2] == ["aq", "opt"] else 2 :])


def new_request_tapped(chat_id: int, message_id: int, data: str | None) -> bool:
    """This tap would answer a request that only just took the place of the
    one answered a moment ago. Refuse it, and don't note it: noting it would
    hold the card again on every tap."""
    now = time.monotonic()
    held = False
    for (chat, tapped), tap in _RECENT_TAPS.items():
        if chat != chat_id or _answers(tap.data) == _answers(data):
            continue
        if tapped == message_id and not tap.gone and now - tap.held_from < _FORGET_S:
            # The new buttons beat Telegram's reply to our edit: count from now.
            tap.gone, tap.held_from = True, now
        if (message_id in tap.holds or tap.deleted) and (
            now - tap.held_from < TAP_GUARD_S
        ):
            held = True
    return held or any(
        chat == chat_id
        and (shown_on == message_id or card.deleted)
        and card.left != _answers(data)
        and now - card.left_at < TAP_GUARD_S
        for (chat, shown_on), card in _CARDS.items()
    )


def _request_id(answers: str) -> str:
    return re.sub(r"^q\d+:", "", answers)


def question_on_card(chat_id: int, message_id: int) -> tuple[str, int] | None:
    """The question a message's buttons answer now, else the last one they did:
    its request id and index."""
    card = _CARDS.get((chat_id, message_id))
    if card is None:
        return None
    question = re.fullmatch(r"q(\d+):(.+)", card.answers or card.left)
    return (question[2], int(question[1])) if question is not None else None


def text_was_for_another(
    chat_id: int, request_id: str, answered: Iterable[tuple[str, float]]
) -> bool:
    """#1818: text typed now can't be meant for *request_id*'s question: it
    only just took another's place, or another was answered a moment ago
    (``answered``) and its buttons haven't gone from the chat yet. Those can
    stay for ever (a lost edit), so they don't count once the question has had
    a card of its own for long enough to be read."""
    now = time.monotonic()
    cards = [card for (chat, _), card in _CARDS.items() if chat == chat_id]
    if any(
        _request_id(card.answers) == request_id and now - card.left_at < TAP_GUARD_S
        for card in cards
    ):
        return True
    on_screen = {_request_id(card.answers) for card in cards}
    if any(
        _request_id(card.answers) == request_id and now - card.since >= TAP_GUARD_S
        for card in cards
    ):
        on_screen = set()
    return any(
        now - at < (_FORGET_S if other in on_screen else TAP_GUARD_S)
        for other, at in answered
        if other != request_id
    )


def just_tapped(chat_id: int, message_id: int) -> bool:
    now = time.monotonic()
    return any(
        chat == chat_id
        and message_id in tap.holds
        and now - tap.held_from < TAP_GUARD_S
        for (chat, _), tap in _RECENT_TAPS.items()
    ) or (
        (card := _CARDS.get((chat_id, message_id))) is not None
        and now - card.left_at < TAP_GUARD_S
    )
