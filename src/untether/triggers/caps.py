"""Per-trigger daily run cap and quiet hours (#1568).

``gate()`` is the one check for crons and webhooks. It is synchronous, so two
webhook requests on the event loop can't both take the last slot: a slot is
counted in the same step as the check, and ``refund()`` hands it back when
nothing ran.

Counts live in ``triggers_caps.json`` next to ``untether.toml`` (0600), never
the run journal, which is best-effort and rotated::

    {"version": 1, "triggers": {
        "cron:nightly": {"day": "2026-12-14", "runs": 3,
                         "noticed": true, "owed": false}}}

``day`` is the trigger's local date: any other date means zero runs, so there
is no midnight timer. ``owed`` is a deferred cron's "run once when the window
ends" flag; it outlives midnight and a restart, and holds no prompt. The file
is written only once a trigger uses these keys, and a missing or corrupt one
starts from zero.
"""

from __future__ import annotations

import datetime
import json
from collections.abc import Collection
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Literal

from .. import shutdown
from ..logging import get_logger
from ..utils.json_state import atomic_write_json
from .history import history_key
from .settings import CronConfig, WebhookConfig

logger = get_logger(__name__)

STATE_FILENAME = "triggers_caps.json"
_STATE_VERSION = 1


@dataclass(frozen=True, slots=True)
class _Record:
    day: str
    runs: int = 0
    noticed: bool = False
    owed: bool = False


@dataclass(slots=True)
class RunSlot:
    """What a run took from the state. Whoever got it from :func:`gate`
    passes it to :func:`refund` when the dispatch ends, which does nothing
    once ``run_job`` was started: the slot is then that task's to refund."""

    key: str
    day: str
    counted: bool  # it used one of ``max_runs_per_day``
    owed: bool  # it was a deferred run
    handed_over: bool = False  # ``run_job`` was started with it
    refunded: bool = False


@dataclass(frozen=True, slots=True)
class Gate:
    outcome: Literal["run", "capped", "quiet_hours"]
    # Set for a run that is counted or was owed.
    slot: RunSlot | None = None
    # The first capped fire of the day: send the notice.
    notify: bool = False


_path: Path | None = None
_records: dict[str, _Record] = {}


def init_caps(config_path: Path) -> None:
    """Load the counts beside *config_path* and persist to them from now on."""
    global _path, _records
    _path = config_path.with_name(STATE_FILENAME)
    _records = _load(_path)


def reset_caps() -> None:
    """Forget the path and every count. Intended for tests."""
    global _path, _records
    _path = None
    _records = {}


def _load(path: Path) -> dict[str, _Record]:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("triggers.caps.load_failed", path=str(path), error=str(exc))
        return {}
    triggers = raw.get("triggers") if isinstance(raw, dict) else None
    if not isinstance(triggers, dict) or raw.get("version") != _STATE_VERSION:
        logger.warning("triggers.caps.version_mismatch", path=str(path))
        return {}
    return {
        key: record
        for key, value in triggers.items()
        if (record := _parse_record(value)) is not None
    }


def _parse_record(value: Any) -> _Record | None:
    if not isinstance(value, dict):
        return None
    day, runs = value.get("day"), value.get("runs")
    if not isinstance(day, str) or type(runs) is not int or runs < 0:
        return None
    return _Record(day, runs, value.get("noticed") is True, value.get("owed") is True)


def _save() -> None:
    if _path is None:
        return
    try:
        atomic_write_json(
            _path,
            {
                "version": _STATE_VERSION,
                "triggers": {key: asdict(record) for key, record in _records.items()},
            },
        )
    except (OSError, ValueError, TypeError) as exc:
        # The counts in memory still hold until a restart.
        logger.warning("triggers.caps.write_failed", path=str(_path), error=str(exc))


def _key(trigger: CronConfig | WebhookConfig) -> str:
    kind = "webhook" if isinstance(trigger, WebhookConfig) else "cron"
    return history_key(kind, trigger.id)


def _in_quiet_hours(quiet_hours: str | None, local_now: datetime.datetime) -> bool:
    """Whether the wall clock is in ``"HH:MM-HH:MM"`` (validated zero-padded
    times, so they compare as text). The end minute is outside the window."""
    if quiet_hours is None:
        return False
    start, end = quiet_hours.split("-")
    now = f"{local_now:%H:%M}"
    if start < end:
        return start <= now < end
    return now >= start or now < end


def gate(trigger: CronConfig | WebhookConfig, local_now: datetime.datetime) -> Gate:
    """Decide whether *trigger* may run now, and count the run if so.

    *local_now* is the wall clock in the trigger's zone. Quiet hours come
    before the cap, so a quiet fire never uses a slot. Any outcome outside the
    window settles an owed run: it runs now or, capped, is dropped.
    """
    cap = trigger.max_runs_per_day
    if cap is None and trigger.quiet_hours is None:
        return Gate("run")
    key = _key(trigger)
    today = local_now.date().isoformat()
    old = _records.get(key, _Record(today))
    new = old if old.day == today else _Record(today)
    if _in_quiet_hours(trigger.quiet_hours, local_now):
        result = Gate("quiet_hours")
        new = replace(new, owed=trigger.quiet_hours_mode == "defer")
    elif cap is not None and new.runs >= cap:
        result = Gate("capped", notify=not new.noticed)
        new = replace(new, owed=False, noticed=True)
    else:
        counted = cap is not None
        slot = RunSlot(key, today, counted, old.owed) if counted or old.owed else None
        result = Gate("run", slot=slot)
        new = replace(new, owed=False, runs=new.runs + counted)
    if new != old:
        _records[key] = new
        _save()
    return result


def refund(
    slot: RunSlot | None, *, cancelled: bool = False, by_run: bool = False
) -> None:
    """Give *slot* back, once. ``by_run``: the caller is the ``run_job`` task
    the slot was handed to; anyone else is ignored after the hand-over. After
    local midnight the slot belongs to a day that is over, so the new day's
    count is left alone.

    A deferred run is owed again only if it was *cancelled* or a restart is
    under way: the next process releases it. After any other failure it would
    be retried every minute, or crash every start if it raised.
    """
    if slot is None or slot.refunded or (slot.handed_over and not by_run):
        return
    slot.refunded = True
    old = _records.get(slot.key)
    if old is None:
        return
    new = old
    if slot.counted and old.day == slot.day and old.runs > 0:
        new = replace(new, runs=old.runs - 1)
    if slot.owed and (cancelled or shutdown.is_shutting_down()):
        new = replace(new, owed=True)
    if new != old:
        _records[slot.key] = new
        _save()


def forget_owed(slot: RunSlot | None) -> None:
    """A one-shot was marked fired: it is never owed again, whether its run
    is cut short after this or already was."""
    if slot is None or not slot.owed:
        return
    slot.owed = False
    record = _records.get(slot.key)
    if record is not None and record.owed:
        _records[slot.key] = replace(record, owed=False)
        _save()


def owed_run_due(cron: CronConfig, local_now: datetime.datetime) -> bool:
    """Whether *cron* has a deferred run and its quiet window is over. The flag
    is dropped if the cron no longer defers (edited since)."""
    key = _key(cron)
    record = _records.get(key)
    if record is None or not record.owed:
        return False
    if cron.quiet_hours_mode != "defer":
        _records[key] = replace(record, owed=False)
        _save()
        return False
    return not _in_quiet_hours(cron.quiet_hours, local_now)


def runs_today(
    trigger: CronConfig | WebhookConfig, local_now: datetime.datetime
) -> int:
    record = _records.get(_key(trigger))
    if record is None or record.day != local_now.date().isoformat():
        return 0
    return record.runs


def prune_caps(cron_ids: Collection[str], webhook_ids: Collection[str]) -> None:
    """Forget triggers that left the config (ids of skipped, invalid entries
    count as present, so a typo doesn't reset a day's count)."""
    valid = {history_key("cron", i) for i in cron_ids}
    valid |= {history_key("webhook", i) for i in webhook_ids}
    dropped = sorted(set(_records) - valid)
    if not dropped:
        return
    for key in dropped:
        del _records[key]
    _save()
    logger.info("triggers.caps.pruned", dropped=dropped)
