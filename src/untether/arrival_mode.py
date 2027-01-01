"""The permission mode a message was sent in, kept until its run starts (#1869).

A prompt can wait for a while: behind a running turn, a first start, a voice
note's transcription or Telegram's pacing. Its settings are read when it starts,
so a ``/planmode off`` sent after it let a Plan first prompt change files with
no plan. The poll loop records the topic's and the chat's mode per engine as
each message arrives; whoever resolves its options then holds it to that mode
unless the chat has become stricter (``run_options.held_mode``). In memory, like
the queue itself: a message without a record runs in the mode of the moment, as
triggers, loops, ``/at`` and an approved plan's own run do.

A settings command sent just before the message may still be on its way (#1265).
The record names those commands, and what they change, and nothing else, still
changes it.

The run's start can take a while too (its card, memory, the engine's own checks),
so the runner compares the mode once more right before it launches the engine
(:func:`check_start`, #1915).

Not covered: the default mode in ``untether.toml`` changed (hot reload) while a
message waits with no mode set in its chat.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

# (the topic's own mode, the chat's); None: not set there.
Modes = tuple[str | None, str | None]
# Its settings file has never been read: the disk failed at the start.
UNKNOWN = "?"
# #1916: what ``plan_auto_overruled`` answers while a change of mode has reached
# the bot and isn't through: it may be a stricter one.
CHANGING = "changing"


@dataclass(slots=True)
class _Record:
    modes: dict[str, Modes]
    thread_id: int | None
    # Settings commands sent before the message that hadn't landed.
    awaiting: frozenset[object]
    # The messages it runs as one prompt with, itself included.
    parts: set[int] = field(default_factory=set)
    # What its card says, while the mode it was sent in decides.
    note: str | None = None
    now: Callable[[str], Modes] | None = None


_RECORDS: OrderedDict[tuple[int, int], _Record] = OrderedDict()
# Most messages never start a run and just age out.
_RECORDS_MAX = 4096
# What is left of the records that aged out, per chat: the newest message among
# them, and every mode one of them was sent in, per engine. A message that still
# waits after that many newer ones is held to all of these: stricter, maybe, than
# the mode it was sent in, never looser.
_AGED_OUT: dict[int, tuple[int, dict[str, set[str | None]]]] = {}

# The settings command that is running (``settings_barrier``).
SOURCE: ContextVar[object | None] = ContextVar(
    "untether_settings_command", default=None
)

# #1922: the tap that is handled: the id of its own record, never a message's.
TAP: ContextVar[int] = ContextVar("untether_answer_tap", default=0)

# #1915: the runner this run launches with. A config reload replaces the
# router's, whose own default mode may be another one.
RUNNER: ContextVar[Any] = ContextVar("untether_launching_runner", default=None)

# #1874: a chat's or topic's mode for an engine, if it is stricter than
# plan-auto now (installed by the Telegram loop, which has the stores).
_OVERRULES_PLAN_AUTO: Callable[[int, int | None, str], str | None] | None = None
# #1850: ``(chat, topic, engine, the options a turn runs with, message)`` -> the
# name of the mode the chat is in now, or the message was sent in, if that is
# stricter than the turn's.
type _Stricter = Callable[[int, int | None, str, Any, int | None], str | None]
_STRICTER_THAN_TURN: _Stricter | None = None
# #1915: ``(chat, topic, engine, the options a run was prepared with)`` -> the
# options and the line for its card if it has to start in a stricter mode.
type _AtStart = Callable[[int, int | None, str, Any], Awaitable[tuple[Any, str] | None]]
_AT_START: _AtStart | None = None
# #1962: ``(chat, topic, engine, the mode an approved plan runs in, tap)`` -> the
# name of the mode the chat was in at that tap (``TAP``), or is in now, if that is
# stricter.
type _ThanPlan = Callable[[int, int | None, str, str, int | None], str | None]
_STRICTER_THAN_PLAN: _ThanPlan | None = None


def install_plan_auto_check(
    fn: Callable[[int, int | None, str], str | None] | None,
    than_turn: _Stricter | None = None,
    at_start: _AtStart | None = None,
    than_plan: _ThanPlan | None = None,
) -> None:
    global _OVERRULES_PLAN_AUTO, _STRICTER_THAN_TURN, _AT_START, _STRICTER_THAN_PLAN
    _OVERRULES_PLAN_AUTO, _STRICTER_THAN_TURN, _AT_START = fn, than_turn, at_start
    _STRICTER_THAN_PLAN = than_plan


class StricterMode(Exception):
    """#1915: the engine wasn't launched, because the chat has a stricter mode
    by now. Prepare the run again with ``options``."""

    def __init__(self, options: Any, note: str) -> None:
        super().__init__(note)
        self.options, self.note = options, note


async def check_start(engine: str) -> None:
    """#1915: a runner asks this right before it launches the engine, with no
    await in between, and lets :class:`StricterMode` through to the bridge."""
    from .runners.run_options import get_run_options
    from .utils.paths import get_run_channel_id, get_run_thread_id

    chat_id = get_run_channel_id()
    if _AT_START is None or chat_id is None:
        return
    change = await _AT_START(chat_id, get_run_thread_id(), engine, get_run_options())
    if change is not None:
        raise StricterMode(*change)


def stricter_than_turn(
    chat_id: int,
    thread_id: int | None,
    engine: str,
    options: Any,
    message_id: int | None,
) -> str | None:
    if _STRICTER_THAN_TURN is None:
        return None
    return _STRICTER_THAN_TURN(chat_id, thread_id, engine, options, message_id)


def stricter_than_plan(
    chat_id: int, thread_id: int | None, engine: str, own: str, tap: int | None = None
) -> str | None:
    if _STRICTER_THAN_PLAN is None:
        return None
    return _STRICTER_THAN_PLAN(chat_id, thread_id, engine, own, tap)


def plan_auto_overruled(engine: str, *, approved: bool = False) -> str | None:
    """#1874: asked by a plan-auto run right before its plan is approved by
    itself: the stricter mode the chat or topic was switched to meanwhile (or
    ``CHANGING``: the run never waits here for the command), else None. A trigger's own mode stands. ``approved``: asked by the run that
    carries the plan out, whose own mode says nothing."""
    from .runners.run_options import get_run_options
    from .utils.paths import get_run_channel_id, get_run_thread_id

    options, chat_id = get_run_options(), get_run_channel_id()
    if (
        _OVERRULES_PLAN_AUTO is None
        or chat_id is None
        or (
            not approved
            and options is not None
            and options.trigger_permission_mode is not None
        )
    ):
        return None
    return _OVERRULES_PLAN_AUTO(chat_id, get_run_thread_id(), engine)


def note_arrival(
    chat_id: int,
    message_id: int,
    modes: Mapping[str, Modes],
    *,
    thread_id: int | None = None,
    awaiting: Collection[object] = (),
    now: Callable[[str], Modes] | None = None,
) -> None:
    """The modes per engine as the message arrives. ``thread_id``: its topic,
    where topics have settings of their own. ``now``: the modes at the time of
    the call, for a part that is still ``UNKNOWN`` then: nobody changed it."""
    key = (chat_id, message_id)
    _RECORDS[key] = _Record(
        dict(modes), thread_id, frozenset(awaiting), parts={message_id}, now=now
    )
    _RECORDS.move_to_end(key)
    while len(_RECORDS) > _RECORDS_MAX:
        _age_out()


def _age_out() -> None:
    (chat_id, message_id), record = _RECORDS.popitem(last=False)
    newest, modes = _AGED_OUT.get(chat_id, (message_id, {}))
    parts = [record, *(_RECORDS.get((chat_id, part)) for part in record.parts)]
    for part in parts:  # one that ran as one prompt with it, too
        for engine in part.modes if part is not None else ():
            modes.setdefault(engine, set()).add(_mode(part, engine))
    _AGED_OUT[chat_id] = (max(newest, message_id), modes)


def _mode(record: _Record, engine: str) -> str | None:
    modes = record.modes[engine]
    if UNKNOWN in modes and record.now is not None:
        pairs = zip(modes, record.now(engine), strict=True)
        modes = tuple(now if mode == UNKNOWN else mode for mode, now in pairs)
    return modes[0] or modes[1]


def _aged_out_modes(chat_id: int, message_id: int, engine: str) -> list[str | None]:
    newest, modes = _AGED_OUT.get(chat_id, (None, {}))
    if newest is None or message_id > newest:
        return []
    return sorted(modes.get(engine, ()), key=lambda mode: mode or "")


def mode_changed(
    chat_id: int,
    thread_id: int | None,
    engine: str,
    mode: str | None,
    *,
    was: str | None,
    asked: bool,
) -> None:
    """A settings store writes a mode (``thread_id`` None: the chat's).
    ``asked``: by a command that sets the mode, also to what it was already;
    another setting only carries it along."""
    source = SOURCE.get()
    for (chat, _), record in _RECORDS.items():
        if chat != chat_id or thread_id not in (None, record.thread_id):
            continue
        topic, whole = record.modes.get(engine, (None, None))
        if asked and source is not None and source in record.awaiting:
            new = mode
        elif (whole if thread_id is None else topic) == UNKNOWN:
            new = was
        else:
            continue
        record.modes[engine] = (topic, new) if thread_id is None else (new, whole)


def adopt_tap(chat_id: int, message_id: int) -> None:
    """#1922: the record of the tap being handled (``TAP``) becomes its card's,
    in place of any older one. Call it once the tap has the card: one that is
    refused must not change what an earlier one is held to."""
    record = _RECORDS.pop((chat_id, TAP.get()), None)
    if record is not None:
        record.parts = {message_id}
        _RECORDS[chat_id, message_id] = record
        _RECORDS.move_to_end((chat_id, message_id))


def hold_to(chat_id: int, message_id: int, engine: str, mode: str) -> None:
    """#1922: the message was sent in *mode*, whatever its chat's was."""
    if (record := _RECORDS.get((chat_id, message_id))) is not None:
        record.modes[engine] = (None, mode)


def awaited(chat_id: int, message_id: int) -> frozenset[object] | None:
    """The settings commands sent before it that hadn't landed; None: not known."""
    record = _RECORDS.get((chat_id, message_id))
    return record.awaiting if record is not None else None


def waiting(chat_id: int, message_id: int) -> bool:
    return (chat_id, message_id) in _RECORDS


def join(chat_id: int, message_ids: Iterable[int]) -> None:
    """These messages run as one prompt: it is held to each one's mode."""
    records = [r for i in message_ids if (r := _RECORDS.get((chat_id, i))) is not None]
    parts = set[int]().union(*(record.parts for record in records))
    for part in parts:
        if (record := _RECORDS.get((chat_id, part))) is not None:
            record.parts = parts


def arrival_modes(chat_id: int, message_id: int, engine: str) -> list[str | None]:
    """The mode of each part (None: none set)."""
    record = _RECORDS.get((chat_id, message_id))
    if record is None:
        return _aged_out_modes(chat_id, message_id, engine)
    found: list[str | None] = []
    for message in sorted(record.parts):
        part = _RECORDS.get((chat_id, message))
        if part is None:
            found += _aged_out_modes(chat_id, message, engine)
        elif engine in part.modes:
            found.append(_mode(part, engine))
    return found


def set_note(chat_id: int, message_id: int, note: str | None) -> None:
    if (record := _RECORDS.get((chat_id, message_id))) is not None:
        record.note = note


def started(chat_id: int, message_id: int) -> str | None:
    """Its run or turn has begun: forget it. Returns the line for its card."""
    record = _RECORDS.get((chat_id, message_id))
    if record is None:
        return None
    for part in record.parts:
        _RECORDS.pop((chat_id, part), None)
    return record.note
