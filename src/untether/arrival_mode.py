"""The permission mode a message was sent in, kept until its run starts (#1869).

A prompt can wait for a while: behind a running turn, a first start, a voice
note's transcription or Telegram's pacing. Its settings are read when it starts,
so a ``/planmode off`` sent after it let a Plan first prompt change files with
no plan. The poll loop records the chat's (or topic's) mode per engine as each
message arrives; whoever resolves its options then holds it to that mode unless
the chat has become stricter (``run_options.held_mode``). In memory, like the
queue itself: a message without a record runs in the mode of the moment, as
triggers, loops, ``/at`` and an approved plan's own run do.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass


@dataclass(slots=True)
class _Record:
    # One per message: a merged prompt has several, and is held to each.
    modes: tuple[Mapping[str, str | None], ...]
    # What its card says, while the mode it was sent in decides.
    note: str | None = None


_RECORDS: OrderedDict[tuple[int, int], _Record] = OrderedDict()
# Most messages never start a run and just age out.
_RECORDS_MAX = 4096


def note_arrival(
    chat_id: int, message_id: int, modes: Mapping[str, str | None]
) -> None:
    """The mode set per engine (None: no override) as the message arrives."""
    _RECORDS[(chat_id, message_id)] = _Record((modes,))
    _RECORDS.move_to_end((chat_id, message_id))
    while len(_RECORDS) > _RECORDS_MAX:
        _RECORDS.popitem(last=False)


def waiting(chat_id: int, message_id: int) -> bool:
    return (chat_id, message_id) in _RECORDS


def join(chat_id: int, message_ids: Iterable[int]) -> None:
    """These messages run as one prompt: it is held to every one's mode."""
    keys = [k for i in message_ids if (k := (chat_id, i)) in _RECORDS]
    modes = tuple(m for key in keys for m in _RECORDS[key].modes)
    for key in keys:
        _RECORDS[key].modes = modes


def arrival_modes(chat_id: int, message_id: int, engine: str) -> list[str | None]:
    record = _RECORDS.get((chat_id, message_id))
    if record is None:
        return []
    return [modes[engine] for modes in record.modes if engine in modes]


def set_note(chat_id: int, message_id: int, note: str | None) -> None:
    if (record := _RECORDS.get((chat_id, message_id))) is not None:
        record.note = note


def started(chat_id: int, message_id: int) -> str | None:
    """Its run or turn has begun: forget it. Returns the line for its card."""
    record = _RECORDS.pop((chat_id, message_id), None)
    return record.note if record is not None else None
