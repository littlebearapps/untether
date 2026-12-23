"""#1738: hold a card's cancel button around a tap on its answer buttons.

Answering a card shrinks its keyboard to the cancel button, which can land
where Approve was, so the second of two quick taps cancelled the run. The
button is held for :data:`TAP_GUARD_S` after the tap, and again from the
moment the tapped buttons are gone: in a busy group that edit is paced and
lands seconds later. Between the two the card still shows the old buttons, so
a cancel tap there is meant. A typed ``/cancel`` never asks.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

__all__ = ["TAP_GUARD_S", "just_tapped", "note_buttons_sent", "note_card_tapped"]

TAP_GUARD_S = 2.0
# How long a tap waits for its buttons to go (a paced group edit takes a few
# seconds); this also bounds the state when that edit fails.
_FORGET_S = 60.0


@dataclass(slots=True)
class _Tap:
    held_from: float
    data: str | None
    holds: tuple[int, ...]
    gone: bool = False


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


def note_buttons_sent(chat_id: int, message_id: int, reply_markup: Any) -> None:
    """Telegram has taken an edit (or, with None, a delete) of this message."""
    tap = _RECENT_TAPS.get((chat_id, message_id))
    if tap is None or tap.gone:
        return
    rows = (reply_markup or {}).get("inline_keyboard") or []
    if any(button.get("callback_data") == tap.data for row in rows for button in row):
        return
    now = time.monotonic()
    tap.gone = True
    if now - tap.held_from < _FORGET_S:
        tap.held_from = now


def just_tapped(chat_id: int, message_id: int) -> bool:
    now = time.monotonic()
    return any(
        chat == chat_id
        and message_id in tap.holds
        and now - tap.held_from < TAP_GUARD_S
        for (chat, _), tap in _RECENT_TAPS.items()
    )
