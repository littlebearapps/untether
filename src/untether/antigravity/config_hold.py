"""Queued messages wait when agy's config changes during a run.

A run in Workspace or Plan first whose re-scan finds agy's own config changed
(or can't rule that out) says so in its final. A message sent before that
final waits in the queue: ``ThreadScheduler`` asks :func:`hold_for` before it
starts one, and a message sent after the final, or a tap on Run anyway, lets
the queue go on. Full access and Ask me never note a change here.
"""

from __future__ import annotations

import math
import os
import time
from dataclasses import dataclass
from pathlib import Path

from ..scheduler import JobHold
from ..utils import antigravity_scan


@dataclass(slots=True)
class _Change:
    cwd: Path
    paths: tuple[str, ...]
    found_at: float
    # When the run's final was out; until then nobody has been told.
    told_at: float = math.inf


# Real project root -> its latest change. One small entry per project.
_CHANGES: dict[str, _Change] = {}


def _root(cwd: Path) -> str:
    return os.path.realpath(antigravity_scan.find_project_root(cwd))


def note_change(cwd: Path, paths: list[str]) -> None:
    """``paths``: what changed; empty when the re-scan couldn't tell."""
    _CHANGES[_root(cwd)] = _Change(cwd, tuple(paths), time.monotonic())


def run_ended(cwd: Path | None) -> None:
    """A run in ``cwd`` is over and its final is out."""
    for change in _CHANGES.values():
        if change.cwd == cwd and change.told_at == math.inf:
            change.told_at = time.monotonic()


def pending() -> bool:
    return bool(_CHANGES)


def hold_for(cwd: Path) -> JobHold | None:
    """Blocking (looks up the project root); None when nothing changed."""
    change = _CHANGES.get(_root(cwd))
    if change is None:
        return None
    shown = ", ".join(change.paths[:3])
    if len(change.paths) > 3:
        shown += f" and {len(change.paths) - 3} more"
    what = f"agy's config changed during the last run ({shown})"
    if not change.paths:
        what = "Untether couldn't check agy's config after the last run"
    return JobHold(
        since=change.found_at,
        until=change.told_at,
        note=(
            f"⏸ Held: {what}. Check it first. Then tap Run anyway to start the"
            " held messages, or send a new message: it runs after them."
        ),
    )
