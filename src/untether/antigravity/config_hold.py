"""Queued messages wait when agy's config changes during a run.

A run in Workspace or Plan first whose re-scan finds agy's own config changed
(or can't rule that out) says so in its final. A message sent before that
final waits in the queue: ``ThreadScheduler`` asks :func:`hold_for` before it
starts one, and a message sent after the final, or a tap on Run anyway, lets
the queue go on. When no final said so (the run was cancelled, or its final
never arrived), a notice of its own does (``held_jobs.announce_changes``), or
the held card of the next message. Full access and Ask me never note a change here.

Everything but :func:`root_of` runs on the event loop.
"""

from __future__ import annotations

import math
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from pathlib import Path

import anyio

from ..scheduler import JobHold
from ..utils import antigravity_scan
from ..utils.paths import get_run_channel_id

type Place = tuple[object, object]  # chat id, thread id


@dataclass(slots=True)
class _Change:
    paths: set[str] = field(default_factory=set)
    unchecked: bool = False  # a re-scan couldn't tell what changed
    found_at: float = 0.0
    # Runs that found it and haven't sent their final yet.
    untold: set[object] = field(default_factory=set)
    # A run that found it ended without telling anyone: a held card has to.
    unseen: bool = False
    chats: set[int | None] = field(default_factory=set)  # of the runs above
    # Set while a notice of its own is being sent.
    announcing: anyio.Event | None = None
    # Where that notice is, and the ``found_at`` it covers.
    noticed: tuple[Place, float] | None = None
    # When the last of those finals, or that card, was out.
    told_at: float = math.inf
    # Someone let a queue go on after it, so a later change stands alone.
    acknowledged: bool = False


# Real project root -> what changed there. One small entry per project.
_CHANGES: dict[str, _Change] = {}
# The checks after a run going on now, each with its project's root.
_CHECKS: dict[anyio.Event, str] = {}
# The newest ``since`` a :func:`hold_unknown` card showed, and when.
_UNKNOWN_SHOWN: list[tuple[float, float]] = []

_RUN: ContextVar[object | None] = ContextVar("untether_config_hold_run", default=None)


def run_started() -> Token[object | None]:
    return _RUN.set(object())


def run_ended(token: Token[object | None]) -> None:
    """However it ended: whoever still waits for its final won't get one."""
    run = _RUN.get()
    for change in _CHANGES.values():
        if run in change.untold:
            change.untold.discard(run)
            change.unseen = True
    _RUN.reset(token)


def final_out() -> None:
    """The current run's final (or a live turn's) is in the chat."""
    run = _RUN.get()
    for change in _CHANGES.values():
        if run in change.untold:
            change.untold.discard(run)
            _told(change)


def _told(change: _Change) -> None:
    if not change.untold and not change.unseen:
        change.told_at = time.monotonic()


def _card_shown(change: _Change) -> None:
    if change.unseen:
        change.unseen = False
        _told(change)


def root_of(cwd: Path) -> str:
    """Blocking."""
    return os.path.realpath(antigravity_scan.find_project_root(cwd))


def same_project(root: str | None, other: str | None) -> bool:
    """Also one inside the other (a run can move the root: a new ``.git``), or
    either unknown."""
    if root is None or other is None:
        return True
    a, b = Path(root), Path(other)
    return a.is_relative_to(b) or b.is_relative_to(a)


@contextmanager
def checking(root: str) -> Iterator[None]:
    event = anyio.Event()
    _CHECKS[event] = root
    try:
        yield
    finally:
        del _CHECKS[event]
        event.set()


def checks(root: str | None = None) -> list[anyio.Event]:
    return [event for event, at in _CHECKS.items() if same_project(root, at)]


def note_change(root: str, paths: list[str], *, final: bool = True) -> None:
    """``paths``: what changed; empty when the re-scan couldn't tell.
    ``final``: whether the run can still say so (a cancelled one can't)."""
    change = _CHANGES.get(root)
    if change is None or (
        # What nobody has been told yet stays on the record (#1803).
        change.acknowledged and not change.untold and not change.unseen
    ):
        change = _CHANGES[root] = _Change()
    change.acknowledged = False
    change.paths.update(paths)
    change.unchecked |= not paths
    change.found_at = time.monotonic()
    if final:
        change.untold.add(_RUN.get())
    else:
        change.unseen = True
    change.chats.add(get_run_channel_id())
    change.told_at = math.inf


def pending(received_at: float | None = None) -> bool:
    """A change is on record (that a message received then is held for)."""
    if received_at is None:
        return bool(_CHANGES)
    return any(change.told_at >= received_at for change in _CHANGES.values())


def owed() -> bool:
    """Somewhere a change nobody was told about, its notice sent or not."""
    return any(change.unseen for change in _CHANGES.values())


def unannounced(*, chat_id: int | None = None) -> list[str]:
    """The projects with a change nobody was told about and no notice on its
    way (``chat_id``: found by a run of that chat)."""
    return [
        root
        for root, change in _CHANGES.items()
        if change.unseen
        and change.announcing is None
        and (chat_id is None or chat_id in change.chats)
    ]


async def notice_settled(root: str | None) -> None:
    """Wait for a notice on its way (None: for any project) to be in the chat,
    or to have failed: then the change is still owed."""
    while True:
        changes = _CHANGES.values() if root is None else [_CHANGES.get(root)]
        event = next((c.announcing for c in changes if c and c.announcing), None)
        if event is None:
            return
        await event.wait()


def _what(change: _Change) -> str:
    parts = []
    if change.paths:
        shown = antigravity_scan.paths_text(list(change.paths))
        parts.append(f"agy's config changed during a run ({shown})")
    if change.unchecked:
        parts.append("Untether couldn't check all of agy's config after a run")
    return ", and ".join(parts)


def notice_for(root: str, place: Place) -> tuple[str, Callable[[bool], None]]:
    """Markdown naming the unannounced change, and what to call once it is in
    the chat, at *place* (True), or couldn't be sent (False). Until then nobody else
    announces it."""
    change = _CHANGES[root]
    found_at = change.found_at
    event = change.announcing = anyio.Event()

    def settle(delivered: bool) -> None:
        if event.is_set():
            return
        change.announcing = None
        if delivered and change.found_at == found_at:
            change.noticed = place, found_at
            _card_shown(change)
        event.set()

    text = (
        f"⚠️ {_what(change)}, and no answer said so. Check it: the next "
        "Antigravity run in this project starts with it."
    )
    return text, settle


def hold_for(root: str, place: Place | None = None) -> JobHold | None:
    """``place``: where its card goes. A message sent before the notice there
    was read is still held, but its card needn't list the files again."""
    change = _CHANGES.get(root)
    if change is None:
        return None
    what = _what(change)
    if change.noticed == (place, change.found_at):
        what = "agy's config changed (see the ⚠️ message about it here)"
    hold = _hold(change.found_at, change.told_at, what)

    def acknowledge() -> None:
        if change.found_at == hold.since:
            change.acknowledged = True

    def shown() -> None:
        if change.found_at == hold.since:
            _card_shown(change)

    hold.acknowledge = acknowledge
    hold.shown = shown
    return hold


def hold_unknown() -> JobHold:
    """The job's project couldn't be looked up, so any change may be its. Its
    card names no change, so each one still needs a final or a card of its
    own; once shown, it lets the jobs it holds go on with the next message."""
    changes = list(_CHANGES.values())
    # Just past the newest change: Run anyway on that change's own card has
    # the same time and mustn't pass for one on this card, or the reverse.
    since = math.nextafter(max(c.found_at for c in changes), math.inf)
    until = max(c.told_at for c in changes)
    if _UNKNOWN_SHOWN and not any(c.untold for c in changes):
        shown_since, shown_at = _UNKNOWN_SHOWN[0]
        if shown_since == since:
            until = min(until, shown_at)
    hold = _hold(since, until, "Untether couldn't check whether agy's config changed")

    def shown() -> None:
        if not _UNKNOWN_SHOWN or since > _UNKNOWN_SHOWN[0][0]:
            _UNKNOWN_SHOWN[:] = [(since, time.monotonic())]

    hold.shown = shown
    return hold


def _hold(since: float, until: float, what: str) -> JobHold:
    return JobHold(
        since=since,
        until=until,
        note=(
            f"⏸ Held: {what}. Check it first. Then tap Run anyway to start the"
            " held messages, or send a new message: it runs after them."
        ),
    )
