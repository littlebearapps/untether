"""Queued messages wait when agy's config changes during a run.

A run in Workspace or Plan first whose re-scan finds agy's own config changed
(or can't rule that out) says so in its final. A message sent before that
final waits in the queue: ``ThreadScheduler`` asks :func:`hold_for` before it
starts one, and a message sent after the final, or a tap on Run anyway, lets
the queue go on. Full access and Ask me never note a change here.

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
    # When the last of those finals was out.
    told_at: float = math.inf
    # Someone let a queue go on after it, so a later change stands alone.
    acknowledged: bool = False


# Real project root -> what changed there. One small entry per project.
_CHANGES: dict[str, _Change] = {}

_RUN: ContextVar[object | None] = ContextVar("untether_config_hold_run", default=None)


def run_started() -> Token[object | None]:
    return _RUN.set(object())


def run_ended(token: Token[object | None]) -> None:
    """However it ended: a cancelled run has no final to wait for."""
    final_out()
    _RUN.reset(token)


def final_out() -> None:
    """The current run's final (or a live turn's) is in the chat."""
    run = _RUN.get()
    for change in _CHANGES.values():
        if run in change.untold:
            change.untold.discard(run)
            if not change.untold:
                change.told_at = time.monotonic()


def root_of(cwd: Path) -> str:
    """Blocking."""
    return os.path.realpath(antigravity_scan.find_project_root(cwd))


def note_change(root: str, paths: list[str]) -> None:
    """``paths``: what changed; empty when the re-scan couldn't tell."""
    change = _CHANGES.get(root)
    if change is None or change.acknowledged:
        # Another run may still owe its final about the older change (#1803).
        untold = change.untold if change is not None else set()
        change = _CHANGES[root] = _Change(untold=set(untold))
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

    hold.acknowledge = acknowledge
    return hold


def hold_unknown() -> JobHold:
    """The job's project couldn't be looked up, so any change may be its."""
    return _hold(
        max(c.found_at for c in _CHANGES.values()),
        max(c.told_at for c in _CHANGES.values()),
        "Untether couldn't check whether agy's config changed",
    )


def _hold(since: float, until: float, what: str) -> JobHold:
    return JobHold(
        since=since,
        until=until,
        note=(
            f"⏸ Held: {what}. Check it first. Then tap Run anyway to start the"
            " held messages, or send a new message: it runs after them."
        ),
    )
