"""#1738: hold a card's cancel button around a tap on its answer buttons.

Answering a card shrinks its keyboard to the cancel button, which can land
where Approve was, so the second of two quick taps cancelled the run. The
button is held for :data:`TAP_GUARD_S` after the tap, and again from the
moment the tapped buttons are gone: in a busy group that edit is paced and
lands seconds later. Between the two the card still shows the old buttons, so
a cancel tap there is meant. A typed ``/cancel`` never asks.

#1833 / #1817: the same tap can land on the buttons of the *next* request or
question, which nobody has read yet. :func:`new_request_tapped` refuses an
answer to anything but what was just answered, for the same time.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

__all__ = [
    "NEW_REQUEST_TOAST",
    "TAP_GUARD_S",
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
    """Telegram has taken an edit or a delete of this message."""
    tap = _RECENT_TAPS.get((chat_id, message_id))
    if tap is None or tap.gone:
        return
    rows = (reply_markup or {}).get("inline_keyboard") or []
    if any(button.get("callback_data") == tap.data for row in rows for button in row):
        return
    now = time.monotonic()
    tap.gone = True
    tap.deleted = deleted
    if now - tap.held_from < _FORGET_S:
        tap.held_from = now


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
    return held


def just_tapped(chat_id: int, message_id: int) -> bool:
    now = time.monotonic()
    return any(
        chat == chat_id
        and message_id in tap.holds
        and now - tap.held_from < TAP_GUARD_S
        for (chat, _), tap in _RECENT_TAPS.items()
    )
