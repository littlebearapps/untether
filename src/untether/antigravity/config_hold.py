"""Queued messages wait when agy's config changes during a run.

A run in Workspace or Plan first whose re-scan finds agy's own config changed
(or can't rule that out) says so in its final. A message sent before that
final waits in the queue: ``ThreadScheduler`` asks :func:`hold_for` before it
starts one, and a message sent after the final, or a tap on Run anyway, lets
the queue go on. When no final said so (the run was cancelled, or its final
never arrived), the next message is held once and its card says it. Full access and Ask me never note a change here.

Everything but :func:`root_of` runs on the event loop.
"""

from __future__ import annotations

import math
import os
import time
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from pathlib import Path

from ..scheduler import JobHold
from ..utils import antigravity_scan


@dataclass(slots=True)
class _Change:
    paths: set[str] = field(default_factory=set)
    unchecked: bool = False  # a re-scan couldn't tell what changed
    found_at: float = 0.0
    # Runs that found it and haven't sent their final yet.
    untold: set[object] = field(default_factory=set)
    # A run that found it ended without telling anyone: a held card has to.
    unseen: bool = False
    # When the last of those finals, or that card, was out.
    told_at: float = math.inf
    # Someone let a queue go on after it, so a later change stands alone.
    acknowledged: bool = False


# Real project root -> what changed there. One small entry per project.
_CHANGES: dict[str, _Change] = {}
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


def note_change(root: str, paths: list[str]) -> None:
    """``paths``: what changed; empty when the re-scan couldn't tell."""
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
    change.untold.add(_RUN.get())
    change.told_at = math.inf


def pending() -> bool:
    return bool(_CHANGES)


def hold_for(root: str) -> JobHold | None:
    change = _CHANGES.get(root)
    if change is None:
        return None
    parts = []
    if change.paths:
        shown = antigravity_scan.paths_text(list(change.paths))
        parts.append(f"agy's config changed during a run ({shown})")
    if change.unchecked:
        parts.append("Untether couldn't check all of agy's config after a run")
    hold = _hold(change.found_at, change.told_at, ", and ".join(parts))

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
