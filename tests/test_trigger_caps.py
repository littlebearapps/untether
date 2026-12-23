"""Tests for per-trigger ``max_runs_per_day`` and ``quiet_hours`` (#1568).

Every clock is injected: no test sleeps or reads the real time.
"""

from __future__ import annotations

import asyncio
import json
import stat
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import anyio
import anyio.lowlevel
import pytest
from aiohttp.test_utils import TestClient, TestServer
from pydantic import ValidationError
from structlog.testing import capture_logs

from tests import test_trigger_cron
from tests.test_trigger_cron import _PauseAtTicks
from untether import shutdown
from untether.transport import MessageRef
from untether.triggers import caps, history, journal
from untether.triggers.cron import run_cron_scheduler
from untether.triggers.dispatcher import DISPATCH_REFUSED, TriggerDispatcher
from untether.triggers.manager import TriggerManager
from untether.triggers.server import build_webhook_app
from untether.triggers.settings import (
    CronConfig,
    WebhookConfig,
    parse_trigger_config,
    parse_trigger_config_isolated,
    warn_quiet_hours_without_timezone,
)

MELBOURNE = ZoneInfo("Australia/Melbourne")
AUTH = {"Authorization": "Bearer tok_123"}


@pytest.fixture(autouse=True)
def _reset(tmp_path: Path):
    config_path = tmp_path / "untether.toml"
    caps.init_caps(config_path)
    journal.init_journal(config_path)
    history.reset_history()
    yield
    caps.reset_caps()
    journal.reset_journal()


def _cron(**kw: Any) -> CronConfig:
    return CronConfig.model_validate(
        {"id": "c", "schedule": "* * * * *", "prompt": "hi", "timezone": "UTC", **kw}
    )


def _hook_raw(**kw: Any) -> dict[str, Any]:
    return {
        "id": "w",
        "path": "/hooks/w",
        "secret": "tok_123",
        "prompt_template": "Event: {{text}}",
        **kw,
    }


async def _drive_scheduler(monkeypatch: pytest.MonkeyPatch, *args: Any) -> None:
    """One scheduler run, its fake clock undone after (a test may do several)."""
    with monkeypatch.context() as patch:
        await test_trigger_cron._drive_scheduler(patch, *args)


def _utc(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 4, day, hour, minute, tzinfo=UTC)


def _state(tmp_path: Path) -> dict[str, Any]:
    return json.loads((tmp_path / caps.STATE_FILENAME).read_text())["triggers"]


def _outcomes(tmp_path: Path) -> list[str]:
    path = tmp_path / journal.JOURNAL_FILENAME
    if not path.exists():
        return []
    return [json.loads(line)["outcome"] for line in path.read_text().splitlines()]


# ── config ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "bad",
    [
        "21:00",
        "21-07",
        "9:00-17:00",
        "24:00-07:00",
        "21:60-07:00",
        "21:00 - 07:00",
        "21:00–07:00",
        "21:00-07:00\n21:00-08:00",
        "٢١:00-07:00",
        "21:00-21:00",
        "",
    ],
)
def test_bad_quiet_hours_rejected(bad: str) -> None:
    with pytest.raises(ValidationError):
        _cron(quiet_hours=bad)


@pytest.mark.parametrize("bad", [0, -1, True, "3", 1.5])
def test_bad_cap_rejected(bad: Any) -> None:
    with pytest.raises(ValidationError):
        _cron(max_runs_per_day=bad)


def test_mode_needs_a_window() -> None:
    with pytest.raises(ValidationError, match="needs quiet_hours"):
        _cron(quiet_hours_mode="defer")


def test_webhook_can_only_skip() -> None:
    raw = _hook_raw(quiet_hours="21:00-07:00")
    assert WebhookConfig.model_validate({**raw, "quiet_hours_mode": "skip"})
    with pytest.raises(ValidationError, match=r"defer.*is for crons only"):
        WebhookConfig.model_validate({**raw, "quiet_hours_mode": "defer"})


def test_webhook_timezone_is_validated() -> None:
    raw = _hook_raw(max_runs_per_day=1)
    assert WebhookConfig.model_validate({**raw, "timezone": "Australia/Melbourne"})
    with pytest.raises(ValidationError, match="unknown timezone"):
        WebhookConfig.model_validate({**raw, "timezone": "Mars/Base"})


@pytest.mark.parametrize(
    "extra",
    [{"max_runs_per_day": 1}, {"quiet_hours": "21:00-07:00"}, {"timezone": "UTC"}],
)
def test_non_agent_webhook_refuses_the_keys(extra: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="only applies when action='agent_run'"):
        WebhookConfig.model_validate(
            _hook_raw(action="notify_only", message_template="x", **extra)
        )


def test_warns_only_when_quiet_hours_have_no_zone() -> None:
    raw = {
        "crons": [
            {
                "id": "bare",
                "schedule": "0 1 * * *",
                "prompt": "x",
                "quiet_hours": "21:00-07:00",
            },
            {"id": "plain", "schedule": "0 1 * * *", "prompt": "x"},
        ],
        "webhooks": [
            _hook_raw(id="bare-hook", quiet_hours="21:00-07:00"),
            _hook_raw(id="z", path="/z", quiet_hours="21:00-07:00", timezone="UTC"),
        ],
    }
    with capture_logs() as logs:
        warn_quiet_hours_without_timezone(parse_trigger_config(raw))
    assert [(e["kind"], e["trigger_id"]) for e in logs] == [
        ("cron", "bare"),
        ("webhook", "bare-hook"),
    ]
    with capture_logs() as logs:
        warn_quiet_hours_without_timezone(
            parse_trigger_config({**raw, "default_timezone": "UTC"})
        )
    assert logs == []


# ── gate: window, day and state ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("window", "inside", "outside"),
    [
        ("21:00-07:00", ["21:00", "23:59", "00:00", "06:59"], ["07:00", "20:59"]),
        ("12:00-13:30", ["12:00", "13:29"], ["11:59", "13:30", "00:00"]),
        ("00:00-06:00", ["00:00", "05:59"], ["06:00", "23:59"]),
        ("22:00-00:00", ["22:00", "23:59"], ["00:00", "21:59"]),
    ],
)
def test_window_edges(window: str, inside: list[str], outside: list[str]) -> None:
    cron = _cron(quiet_hours=window)
    for text in inside + outside:
        hour, minute = map(int, text.split(":"))
        outcome = caps.gate(cron, _utc(1, hour, minute)).outcome
        assert outcome == ("quiet_hours" if text in inside else "run"), text


def test_quiet_hours_come_before_the_cap(tmp_path: Path) -> None:
    cron = _cron(max_runs_per_day=1, quiet_hours="21:00-07:00")
    assert caps.gate(cron, _utc(1, 3)).outcome == "quiet_hours"
    assert caps.runs_today(cron, _utc(1, 3)) == 0
    assert caps.gate(cron, _utc(1, 8)).outcome == "run"
    # Capped, but still reported as quiet inside the window.
    assert caps.gate(cron, _utc(1, 22)).outcome == "quiet_hours"
    assert caps.gate(cron, _utc(1, 9)).outcome == "capped"


@pytest.mark.parametrize(
    ("before", "midnight"),
    [
        # Clocks go forward on 4 October 2026: a 23-hour day.
        ("2026-10-04T12:59", "2026-10-04T13:00"),
        # Clocks go back on 5 April 2026: a 25-hour day.
        ("2026-04-05T13:59", "2026-04-05T14:00"),
    ],
)
def test_cap_resets_at_local_midnight_on_dst_days(before: str, midnight: str) -> None:
    cron = _cron(max_runs_per_day=1, timezone="Australia/Melbourne")

    def at(text: str) -> datetime:
        utc = datetime.fromisoformat(text).replace(tzinfo=UTC)
        return utc.astimezone(MELBOURNE)

    first = at(before) - timedelta(hours=20)
    assert first.date() == at(before).date()
    assert caps.gate(cron, first).outcome == "run"
    assert caps.gate(cron, at(before)).outcome == "capped"
    assert caps.gate(cron, at(midnight)).outcome == "run"


def test_count_and_notice_survive_a_restart(tmp_path: Path) -> None:
    cron = _cron(max_runs_per_day=2)
    now = _utc(1, 9)
    assert caps.gate(cron, now).outcome == "run"
    caps.init_caps(tmp_path / "untether.toml")
    assert caps.runs_today(cron, now) == 1
    assert caps.gate(cron, now).outcome == "run"
    first = caps.gate(cron, now)
    assert (first.outcome, first.notify) == ("capped", True)
    caps.init_caps(tmp_path / "untether.toml")
    again = caps.gate(cron, now)
    assert (again.outcome, again.notify) == ("capped", False)
    # A new day may notify again.
    assert caps.gate(cron, _utc(2, 0)).outcome == "run"
    assert caps.gate(cron, _utc(2, 0)).outcome == "run"
    assert caps.gate(cron, _utc(2, 0)).notify is True


def test_state_file_is_owner_only_and_only_written_when_used(tmp_path: Path) -> None:
    path = tmp_path / caps.STATE_FILENAME
    assert caps.gate(_cron(), _utc(1, 9)) == caps.Gate("run")
    caps.prune_caps(["c"], [])
    assert not path.exists()
    caps.gate(_cron(max_runs_per_day=1), _utc(1, 9))
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    "content",
    [
        b"{not json",
        b"\xff\xfe",
        b"[]",
        b'{"version": 9, "triggers": {}}',
        b'{"version": 1, "triggers": []}',
        b'{"version": 1, "triggers": {"cron:c": {"day": 3, "runs": 9}}}',
        b'{"version": 1, "triggers": {"cron:c": {"day": "2026-04-01", "runs": -5}}}',
        b'{"version": 1, "triggers": {"cron:c": {"day": "2026-04-01", "runs": true}}}',
    ],
)
def test_corrupt_state_starts_from_zero(tmp_path: Path, content: bytes) -> None:
    (tmp_path / caps.STATE_FILENAME).write_bytes(content)
    caps.init_caps(tmp_path / "untether.toml")
    cron = _cron(max_runs_per_day=1)
    assert caps.gate(cron, _utc(1, 9)).outcome == "run"
    assert caps.gate(cron, _utc(1, 9)).outcome == "capped"


def test_write_failure_keeps_counting(monkeypatch: pytest.MonkeyPatch) -> None:
    def full_disk(*_a: Any, **_k: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(caps, "atomic_write_json", full_disk)
    cron = _cron(max_runs_per_day=1)
    assert caps.gate(cron, _utc(1, 9)).outcome == "run"
    assert caps.gate(cron, _utc(1, 9)).outcome == "capped"


def test_refund_is_once_and_never_crosses_midnight() -> None:
    cron = _cron(max_runs_per_day=2)
    other = caps.gate(cron, _utc(1, 23, 59))
    late = caps.gate(cron, _utc(1, 23, 59))
    caps.refund(late.slot)
    caps.refund(late.slot)
    assert caps.runs_today(cron, _utc(1, 23, 59)) == 1
    caps.refund(other.slot)

    late = caps.gate(cron, _utc(1, 23, 59))
    # Nobody ran since midnight: the stale record isn't today's.
    caps.refund(late.slot)
    assert caps.runs_today(cron, _utc(2, 0)) == 0

    late = caps.gate(cron, _utc(1, 23, 59))
    assert caps.gate(cron, _utc(2, 0)).outcome == "run"
    caps.refund(late.slot)
    assert caps.runs_today(cron, _utc(2, 0)) == 1


def test_reload_keeps_counts_and_prunes_removed(tmp_path: Path) -> None:
    now = _utc(1, 9)
    cron, hook = _cron(max_runs_per_day=3), _hook_raw(max_runs_per_day=3)
    caps.gate(cron, now)
    caps.gate(WebhookConfig.model_validate(hook), now)
    # Both entries have a typo: skipped, but still written in the TOML.
    parsed = parse_trigger_config_isolated(
        {
            "crons": [{"id": "c", "schedule": "nope", "prompt": "x"}],
            "webhooks": [{**hook, "quiet_hours": "late"}],
        }
    )
    assert len(parsed.invalid) == 2
    caps.prune_caps(parsed.cron_ids, parsed.webhook_ids)
    assert sorted(_state(tmp_path)) == ["cron:c", "webhook:w"]
    # A cron and a webhook with one id are separate.
    caps.prune_caps(["c"], ["c"])
    assert sorted(_state(tmp_path)) == ["cron:c"]
    # A lowered cap applies to the runs already counted.
    caps.gate(cron, now)
    assert caps.gate(_cron(max_runs_per_day=1), now).outcome == "capped"


# ── dispatcher: refunds ───────────────────────────────────────────────────


@dataclass
class _Transport:
    fail: bool = False
    raises: bool = False
    sent: list[tuple[int, str]] = field(default_factory=list)

    async def send(self, *, channel_id, message, options=None):
        if self.raises:
            raise RuntimeError("boom")
        if self.fail:
            return None
        self.sent.append((channel_id, message.text))
        return MessageRef(channel_id=channel_id, message_id=len(self.sent))


@dataclass
class _TaskGroup:
    tasks: list = field(default_factory=list)

    def start_soon(self, fn, *args):
        self.tasks.append((fn, args))

    async def run_all(self) -> None:
        while self.tasks:
            fn, args = self.tasks.pop(0)
            await fn(*args)


def _dispatcher(
    transport: _Transport | None = None,
    *,
    refuse: bool = False,
    spawns: tuple[bool, ...] = (True,),
) -> tuple[TriggerDispatcher, _TaskGroup, list[Any], list[Any]]:
    runs: list[Any] = []
    notices: list[Any] = []
    group = _TaskGroup()

    async def run_job(
        chat_id: int, msg_id: int, text: str, *_a: Any, on_spawn: Any = None
    ) -> None:
        # As the real one does during a restart drain.
        if shutdown.is_shutting_down():
            return
        for spawned in spawns if on_spawn else ():
            on_spawn(spawned)
        if spawns == (True,):
            runs.append(text)

    async def budget_check(*_a: Any) -> bool:
        return refuse

    async def cap_notice(*args: Any) -> None:
        notices.append(args)

    dispatcher = TriggerDispatcher(
        run_job=run_job,
        transport=transport or _Transport(),  # type: ignore[arg-type]
        default_chat_id=100,
        task_group=group,  # type: ignore[arg-type]
        budget_check=budget_check,
        cap_notice=cap_notice,
    )
    return dispatcher, group, runs, notices


def _manager(*crons: dict[str, Any], cls: Any = TriggerManager, **kw: Any) -> Any:
    raw = [
        {
            "id": "c",
            "schedule": "* * * * *",
            "prompt": "hi",
            "timezone": "UTC",
            **cron,
        }
        for cron in crons
    ]
    return cls(parse_trigger_config({"enabled": True, "crons": raw}), **kw)


@pytest.mark.anyio
async def test_cron_cap_end_to_end(monkeypatch, tmp_path: Path) -> None:
    history.init_history(tmp_path / "untether.toml")
    dispatcher, group, runs, notices = _dispatcher()
    manager = _manager({"max_runs_per_day": 2})
    ticks = [_utc(1, 23, m) for m in range(56, 60)] + [_utc(2, 0, 0)]
    await _drive_scheduler(monkeypatch, manager, dispatcher, ticks)
    await group.run_all()
    assert runs == ["hi"] * 3  # two before midnight, one after
    assert _outcomes(tmp_path) == ["capped", "capped"]
    assert notices == [("cron:c", 2, "UTC")]  # one for two skips
    history.reset_history()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("case", "outcome"),
    [
        ("refused", "refused"),
        ("announce", "announce_failed"),
        ("empty", "skipped_empty"),
        ("abort", "fetch_aborted"),
        ("not_started", None),
        ("blocked", None),
    ],
)
async def test_slot_is_returned_when_nothing_ran(
    monkeypatch, tmp_path: Path, case: str, outcome: str | None
) -> None:
    monkeypatch.setattr("untether.triggers.dispatcher.SEND_RETRY_DELAYS", ())
    fetched = {"empty": (True, "", ""), "abort": (False, "HTTP 500", None)}

    async def execute_fetch(_cfg: Any) -> Any:
        return fetched[case]

    monkeypatch.setattr("untether.triggers.fetch.execute_fetch", execute_fetch)
    dispatcher, group, runs, notices = _dispatcher(
        _Transport(fail=case == "announce"),
        refuse=case == "refused",
        spawns={"not_started": (), "blocked": (True, False)}.get(case, (True,)),
    )
    cron: dict[str, Any] = {"max_runs_per_day": 1}
    if case in fetched:
        cron["fetch"] = {"type": "http_get", "url": "http://x", "skip_if_empty": True}
    manager = _manager(cron)
    await _drive_scheduler(monkeypatch, manager, dispatcher, [_utc(1, 9)])
    await group.run_all()
    assert _state(tmp_path)["cron:c"]["runs"] == 0
    assert _outcomes(tmp_path) == ([outcome] if outcome else [])
    assert notices == []
    # The slot is really free.
    assert caps.gate(manager.crons[0], _utc(1, 9, 5)).outcome == "run"


@pytest.mark.anyio
async def test_a_started_run_keeps_its_slot(monkeypatch, tmp_path: Path) -> None:
    dispatcher, group, _runs, _notices = _dispatcher()
    manager = _manager({"max_runs_per_day": 1})
    await _drive_scheduler(monkeypatch, manager, dispatcher, [_utc(1, 9)])
    await group.run_all()
    assert _state(tmp_path)["cron:c"]["runs"] == 1


@pytest.mark.anyio
async def test_893_retries_do_not_eat_the_cap(monkeypatch, tmp_path: Path) -> None:
    """A one-shot whose announce fails is retried every minute; each failed
    try hands its slot back, so the retry that lands still runs."""
    monkeypatch.setattr("untether.triggers.dispatcher.SEND_RETRY_DELAYS", ())
    transport = _Transport(fail=True)
    dispatcher, group, runs, _ = _dispatcher(transport)
    manager = _manager(
        {"schedule": "0 9 * * *", "run_once": True, "max_runs_per_day": 1}
    )
    real = transport.send

    async def send(**kw: Any) -> Any:
        transport.fail = len(_outcomes(tmp_path)) < 3
        return await real(**kw)

    monkeypatch.setattr(transport, "send", send)
    ticks = [_utc(1, 9, m) for m in range(5)]
    await _drive_scheduler(monkeypatch, manager, dispatcher, ticks)
    await group.run_all()
    assert _outcomes(tmp_path) == ["announce_failed"] * 3
    assert runs == ["hi"]
    assert manager.cron_ids() == []


# ── crons: run_once, defer, pause, unset keys ─────────────────────────────


@pytest.mark.anyio
async def test_run_once_is_not_consumed_by_quiet_skip_or_cap(
    monkeypatch, tmp_path: Path
) -> None:
    dispatcher, group, runs, _ = _dispatcher()
    once = {"schedule": "0 3,9 * * *", "run_once": True, "quiet_hours": "21:00-07:00"}
    manager = _manager(once)
    await _drive_scheduler(
        monkeypatch, manager, dispatcher, [_utc(1, 3), _utc(1, 7), _utc(1, 8)]
    )
    assert group.tasks == []
    assert manager.cron_ids() == ["c"]
    await _drive_scheduler(monkeypatch, manager, dispatcher, [_utc(1, 9)])
    await group.run_all()
    assert runs == ["hi"]
    assert manager.cron_ids() == []

    # A one-shot sharing its day with a used-up cap (edited after it ran).
    caps.gate(_cron(id="d", max_runs_per_day=1), _utc(1, 9))
    capped = {"id": "d", "schedule": "0 9 * * *", "run_once": True}
    manager = _manager({**capped, "max_runs_per_day": 1})
    await _drive_scheduler(monkeypatch, manager, dispatcher, [_utc(1, 9), _utc(1, 10)])
    assert group.tasks[0][0] is dispatcher.cap_notice and len(group.tasks) == 1
    assert manager.cron_ids() == ["d"]


@pytest.mark.anyio
async def test_defer_releases_one_coalesced_run(monkeypatch, tmp_path: Path) -> None:
    """Three quiet fires, one of them after a restart, become one run at the
    window's end, fetched then and counted on that day."""
    fetches: list[int] = []

    async def execute_fetch(_cfg: Any) -> Any:
        fetches.append(1)
        return True, "", f"data{len(fetches)}"

    monkeypatch.setattr("untether.triggers.fetch.execute_fetch", execute_fetch)
    dispatcher, group, runs, _ = _dispatcher()
    raw = {
        "schedule": "0 22,23,2 * * *",
        "quiet_hours": "21:00-07:00",
        "quiet_hours_mode": "defer",
        "max_runs_per_day": 1,
        "fetch": {"type": "http_get", "url": "http://x"},
    }
    await _drive_scheduler(
        monkeypatch, _manager(raw), dispatcher, [_utc(1, 22), _utc(1, 23)]
    )
    assert _state(tmp_path)["cron:c"]["owed"] is True
    assert "data" not in (tmp_path / caps.STATE_FILENAME).read_text()
    caps.init_caps(tmp_path / "untether.toml")
    ticks = [_utc(2, 2), _utc(2, 6, 59)]
    await _drive_scheduler(monkeypatch, _manager(raw), dispatcher, ticks)
    assert fetches == [] and group.tasks == []
    ticks = [_utc(2, 7), _utc(2, 7, 1), _utc(2, 8)]
    await _drive_scheduler(monkeypatch, _manager(raw), dispatcher, ticks)
    await group.run_all()
    assert len(runs) == 1 and "data1" in runs[0] and fetches == [1]
    assert _outcomes(tmp_path) == ["quiet_hours"] * 3
    record = _state(tmp_path)["cron:c"]
    assert record == {"day": "2026-04-02", "runs": 1, "noticed": False, "owed": False}


@pytest.mark.anyio
async def test_release_and_match_in_one_minute_is_one_run(monkeypatch) -> None:
    dispatcher, group, runs, _ = _dispatcher()
    manager = _manager(
        {
            "schedule": "0 * * * *",
            "quiet_hours": "21:00-07:00",
            "quiet_hours_mode": "defer",
        }
    )
    ticks = [_utc(2, 5), _utc(2, 6), _utc(2, 7), _utc(2, 7, 1)]
    await _drive_scheduler(monkeypatch, manager, dispatcher, ticks)
    await group.run_all()
    assert runs == ["hi"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("quiet_fire", "last_quiet", "release"),
    [
        # 07:00 AEDT on the day clocks go forward (4 October 2026).
        ("2026-10-03T12:00", "2026-10-03T19:59", "2026-10-03T20:00"),
        # 07:00 AEST on the day clocks go back (5 April 2026).
        ("2026-04-04T12:00", "2026-04-04T20:59", "2026-04-04T21:00"),
    ],
)
async def test_defer_release_follows_the_wall_clock_on_dst_days(
    monkeypatch, quiet_fire: str, last_quiet: str, release: str
) -> None:
    quiet, last, end = (
        datetime.fromisoformat(t).replace(tzinfo=UTC)
        for t in (quiet_fire, last_quiet, release)
    )
    dispatcher, group, runs, _ = _dispatcher()
    local = quiet.astimezone(MELBOURNE)
    manager = _manager(
        {
            "schedule": f"{local.minute} {local.hour} * * *",
            "timezone": "Australia/Melbourne",
            "quiet_hours": "21:00-07:00",
            "quiet_hours_mode": "defer",
        }
    )
    await _drive_scheduler(monkeypatch, manager, dispatcher, [quiet, last])
    assert group.tasks == []
    await _drive_scheduler(monkeypatch, manager, dispatcher, [end])
    await group.run_all()
    assert runs == ["hi"]


@pytest.mark.anyio
async def test_deferred_run_is_held_while_paused(monkeypatch) -> None:
    dispatcher, group, runs, _ = _dispatcher()
    raw = {
        "schedule": "0 5 * * *",
        "run_once": True,
        "quiet_hours": "21:00-07:00",
        "quiet_hours_mode": "defer",
    }
    manager = _manager(raw, cls=_PauseAtTicks, paused_ticks={1, 2})
    ticks = [_utc(2, 5), _utc(2, 7), _utc(2, 8)]
    await _drive_scheduler(monkeypatch, manager, dispatcher, ticks)
    assert group.tasks == []
    assert manager.cron_ids() == ["c"]
    await _drive_scheduler(monkeypatch, manager, dispatcher, [_utc(2, 9)])
    await group.run_all()
    assert runs == ["hi"]
    assert manager.cron_ids() == []  # a deferred one-shot is consumed once run


@pytest.mark.anyio
async def test_deferred_run_goes_through_the_days_cap(
    monkeypatch, tmp_path: Path
) -> None:
    dispatcher, group, runs, _ = _dispatcher()
    manager = _manager(
        {
            "schedule": "0 1,5 * * *",
            "quiet_hours": "04:00-07:00",
            "quiet_hours_mode": "defer",
            "max_runs_per_day": 1,
        }
    )
    ticks = [_utc(2, 1), _utc(2, 5), _utc(2, 7), _utc(2, 7, 1)]
    await _drive_scheduler(monkeypatch, manager, dispatcher, ticks)
    await group.run_all()
    assert runs == ["hi"]
    # Dropped, not retried every minute until midnight.
    assert _outcomes(tmp_path) == ["quiet_hours", "capped"]


@pytest.mark.anyio
async def test_owed_run_is_dropped_when_the_cron_stops_deferring(
    monkeypatch, tmp_path: Path
) -> None:
    dispatcher, group, _runs, _ = _dispatcher()
    raw = {"schedule": "0 5 * * *", "quiet_hours": "21:00-07:00"}
    manager = _manager({**raw, "quiet_hours_mode": "defer"})
    await _drive_scheduler(monkeypatch, manager, dispatcher, [_utc(2, 5)])
    await _drive_scheduler(monkeypatch, _manager(raw), dispatcher, [_utc(2, 7)])
    assert group.tasks == []
    assert _state(tmp_path)["cron:c"]["owed"] is False


@pytest.mark.anyio
async def test_unset_keys_behave_as_before(monkeypatch, tmp_path: Path) -> None:
    dispatcher, group, _runs, _ = _dispatcher()
    seen: list[dict[str, Any]] = []

    async def dispatch_cron(_cron: Any, **kw: Any) -> str:
        seen.append(kw)
        return DISPATCH_REFUSED

    class Spy:
        pass

    spy = Spy()
    spy.dispatch_cron = dispatch_cron  # type: ignore[attr-defined]
    await _drive_scheduler(monkeypatch, _manager({}), spy, [_utc(1, 3)])
    assert seen == [{}]
    await _drive_scheduler(monkeypatch, _manager({}), dispatcher, [_utc(1, 3)])
    assert group.tasks[0][0] is dispatcher.run_job
    assert not (tmp_path / caps.STATE_FILENAME).exists()
    assert _outcomes(tmp_path) == []


_DEFER = {
    "schedule": "0 5 * * *",
    "quiet_hours": "21:00-07:00",
    "quiet_hours_mode": "defer",
}


@pytest.fixture
def draining(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    flag = [False]
    monkeypatch.setattr("untether.shutdown.is_shutting_down", lambda: flag[0])
    return flag


@pytest.mark.anyio
@pytest.mark.parametrize("run_once", [False, True])
@pytest.mark.parametrize("cap", [{}, {"max_runs_per_day": 1}])
# The second schedule also matches in the minute the window ends.
@pytest.mark.parametrize("schedule", ["0 5 * * *", "0 5,7 * * *"])
async def test_owed_run_waits_out_a_restart_drain(
    monkeypatch, tmp_path: Path, draining, run_once: bool, cap: Any, schedule: str
) -> None:
    config_path = tmp_path / "untether.toml"
    raw = {**_DEFER, **cap, "schedule": schedule, "run_once": run_once}
    dispatcher, group, runs, _ = _dispatcher()
    manager = _manager(raw, config_path=config_path)
    await _drive_scheduler(monkeypatch, manager, dispatcher, [_utc(2, 5)])
    draining[0] = True
    ticks = [_utc(2, 7), _utc(2, 7, 1)]
    await _drive_scheduler(monkeypatch, manager, dispatcher, ticks)
    await group.run_all()
    assert runs == []
    assert dispatcher.transport.sent == []  # type: ignore[attr-defined]

    draining[0] = False
    caps.init_caps(config_path)
    manager = _manager(raw, config_path=config_path)
    ticks = [_utc(2, 7, 2), _utc(2, 7, 3)]
    await _drive_scheduler(monkeypatch, manager, dispatcher, ticks)
    await group.run_all()
    assert runs == ["hi"]
    assert manager.cron_ids() == ([] if run_once else ["c"])


@pytest.mark.anyio
@pytest.mark.parametrize("run_once", [False, True])
async def test_owed_run_survives_a_drain_that_begins_mid_dispatch(
    monkeypatch, tmp_path: Path, draining, run_once: bool
) -> None:
    config_path = tmp_path / "untether.toml"
    raw = {**_DEFER, "run_once": run_once, "max_runs_per_day": 1}
    dispatcher, group, runs, _ = _dispatcher()
    real = dispatcher.transport.send

    async def send(**kw: Any) -> Any:
        draining[0] = True
        return await real(**kw)

    monkeypatch.setattr(dispatcher.transport, "send", send)
    manager = _manager(raw, config_path=config_path)
    ticks = [_utc(2, 5), _utc(2, 7)]
    await _drive_scheduler(monkeypatch, manager, dispatcher, ticks)
    await group.run_all()
    assert runs == []
    record = _state(tmp_path)["cron:c"]
    assert (record["runs"], record["owed"]) == (0, True)

    draining[0] = False
    monkeypatch.setattr(dispatcher.transport, "send", real)
    manager = _manager(raw, config_path=config_path)
    ticks = [_utc(2, 7, 2), _utc(2, 7, 3)]
    await _drive_scheduler(monkeypatch, manager, dispatcher, ticks)
    await group.run_all()
    assert runs == ["hi"]


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["refused", "announce"])
async def test_owed_run_is_not_retried_after_a_refusal(
    monkeypatch, tmp_path: Path, case: str
) -> None:
    monkeypatch.setattr("untether.triggers.dispatcher.SEND_RETRY_DELAYS", ())
    dispatcher, _group, _runs, _ = _dispatcher(
        _Transport(fail=case == "announce"), refuse=case == "refused"
    )
    ticks = [_utc(2, 5), _utc(2, 7), _utc(2, 7, 1), _utc(2, 7, 2)]
    await _drive_scheduler(monkeypatch, _manager(_DEFER), dispatcher, ticks)
    outcome = {"refused": "refused", "announce": "announce_failed"}[case]
    assert _outcomes(tmp_path) == ["quiet_hours", outcome]


async def _cancelled(fn: Any, *args: Any) -> None:
    """Run *fn* until it blocks, then cancel it."""
    async with anyio.create_task_group() as tg:
        tg.start_soon(fn, *args)
        await anyio.wait_all_tasks_blocked()
        tg.cancel_scope.cancel()


@pytest.mark.anyio
@pytest.mark.parametrize("cut", ["cancelled", "raises"])
async def test_cron_dispatch_cut_short(monkeypatch, tmp_path: Path, cut: str) -> None:
    """The slot comes back either way. The deferred run is owed again only
    after a cancellation: an error would repeat at every start."""
    dispatcher, group, _runs, _ = _dispatcher()

    async def send(**_kw: Any) -> Any:
        if cut == "raises":
            raise RuntimeError("boom")
        await anyio.sleep_forever()

    manager = _manager({**_DEFER, "max_runs_per_day": 1})
    await _drive_scheduler(monkeypatch, manager, dispatcher, [_utc(2, 5)])
    monkeypatch.setattr(dispatcher.transport, "send", send)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return _utc(2, 7)

    with monkeypatch.context() as patch:
        patch.setattr("untether.triggers.cron.datetime.datetime", Clock)
        if cut == "raises":
            with pytest.raises(RuntimeError, match="boom"):
                await run_cron_scheduler(manager, dispatcher)
        else:
            await _cancelled(run_cron_scheduler, manager, dispatcher)
    assert group.tasks == []
    record = _state(tmp_path)["cron:c"]
    assert (record["runs"], record["owed"]) == (0, cut == "cancelled")


@pytest.mark.anyio
@pytest.mark.parametrize("cut", ["cancelled", "raises"])
@pytest.mark.parametrize("spawned", [False, True])
async def test_run_job_cut_short(
    monkeypatch, tmp_path: Path, cut: str, spawned: bool
) -> None:
    """Cut short before the engine starts gives the slot back, after it
    doesn't."""
    dispatcher, group, _runs, _ = _dispatcher()

    async def run_job(*_a: Any, on_spawn: Any) -> None:
        if spawned:
            on_spawn(True)
        if cut == "raises":
            raise RuntimeError("boom")
        await anyio.sleep_forever()

    dispatcher.run_job = run_job
    manager = _manager({**_DEFER, "max_runs_per_day": 1})
    ticks = [_utc(2, 5), _utc(2, 7)]
    await _drive_scheduler(monkeypatch, manager, dispatcher, ticks)
    [(fn, args)] = group.tasks
    if cut == "raises":
        with pytest.raises(RuntimeError, match="boom"):
            await fn(*args)
    else:
        await _cancelled(fn, *args)
    record = _state(tmp_path)["cron:c"]
    owed = cut == "cancelled" and not spawned
    assert (record["runs"], record["owed"]) == (int(spawned), owed)


@pytest.mark.anyio
@pytest.mark.parametrize(("reports", "owed"), [((False,), False), ((), True)])
async def test_a_run_cancelled_during_a_drain_is_not_owed_again(
    monkeypatch, tmp_path: Path, draining, reports: tuple[bool, ...], owed: bool
) -> None:
    """``on_spawn(False)`` is a decision (/cancel, a guard); silence during a
    drain is the drain's own refusal."""
    dispatcher, group, _runs, _ = _dispatcher()
    _slow_run_job(dispatcher, reports)
    ticks = [_utc(2, 5), _utc(2, 7)]
    await _drive_scheduler(monkeypatch, _manager(_DEFER), dispatcher, ticks)
    draining[0] = True
    await group.run_all()
    assert _state(tmp_path)["cron:c"]["owed"] is owed


@pytest.mark.anyio
async def test_a_consumed_one_shot_is_never_owed_again(
    monkeypatch, tmp_path: Path
) -> None:
    dispatcher, group, _runs, _ = _dispatcher()

    async def run_job(*_a: Any, on_spawn: Any) -> None:
        await anyio.sleep_forever()

    dispatcher.run_job = run_job
    manager = _manager({**_DEFER, "run_once": True, "max_runs_per_day": 1})
    ticks = [_utc(2, 5), _utc(2, 7)]
    await _drive_scheduler(monkeypatch, manager, dispatcher, ticks)
    [(fn, args)] = group.tasks
    await _cancelled(fn, *args)
    record = _state(tmp_path)["cron:c"]
    assert (record["runs"], record["owed"]) == (0, False)


@pytest.mark.anyio
async def test_a_task_group_that_is_gone_gives_the_slot_back(
    monkeypatch, tmp_path: Path
) -> None:
    dispatcher, group, _runs, _ = _dispatcher()

    def closed(*_a: Any) -> None:
        raise RuntimeError("This task group is not active")

    monkeypatch.setattr(group, "start_soon", closed)
    manager = _manager({"max_runs_per_day": 1})
    with pytest.raises(BaseExceptionGroup):
        await _drive_scheduler(monkeypatch, manager, dispatcher, [_utc(1, 9)])
    assert _state(tmp_path)["cron:c"]["runs"] == 0


# ── webhooks ──────────────────────────────────────────────────────────────


def _app(dispatcher: Any, monkeypatch: Any, now: datetime, **hook: Any) -> Any:
    monkeypatch.setattr("untether.triggers.server._utc_now", lambda: now)
    settings = parse_trigger_config(
        {
            "enabled": True,
            "default_timezone": "Australia/Melbourne",
            "webhooks": [_hook_raw(**hook)],
        }
    )
    return build_webhook_app(settings, dispatcher, TriggerManager(settings))


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.anyio
async def test_two_requests_race_for_the_last_slot(monkeypatch, tmp_path) -> None:
    dispatcher, group, runs, notices = _dispatcher()
    app = _app(dispatcher, monkeypatch, _utc(1, 0), max_runs_per_day=1)
    async with TestClient(TestServer(app)) as cli:

        async def post() -> tuple[int, str]:
            resp = await cli.post("/hooks/w", json={"text": "x"}, headers=AUTH)
            return resp.status, await resp.text()

        got = await asyncio.gather(*(post() for _ in range(4)))
        await _settle()
    assert sorted(got) == [(200, '{"status": "capped"}')] * 3 + [(202, "accepted")]
    await group.run_all()
    assert len(runs) == 1
    assert notices == [("webhook:w", 1, "Australia/Melbourne")]
    assert _outcomes(tmp_path) == ["capped"] * 3


@pytest.mark.anyio
async def test_webhook_quiet_hours_use_its_own_zone(monkeypatch, tmp_path) -> None:
    """12:00 UTC is 23:00 in Melbourne (default_timezone) but midday in UTC."""
    dispatcher, group, _runs, _ = _dispatcher()
    now = _utc(1, 12)
    app = _app(dispatcher, monkeypatch, now, quiet_hours="21:00-07:00")
    async with TestClient(TestServer(app)) as cli:
        resp = await cli.post("/hooks/w", json={"text": "secret payload"}, headers=AUTH)
        assert (resp.status, await resp.json()) == (200, {"status": "quiet_hours"})
    assert group.tasks == []
    assert _outcomes(tmp_path) == ["quiet_hours"]
    for path in tmp_path.iterdir():
        assert b"secret payload" not in path.read_bytes()

    app = _app(dispatcher, monkeypatch, now, quiet_hours="21:00-07:00", timezone="UTC")
    async with TestClient(TestServer(app)) as cli:
        resp = await cli.post("/hooks/w", json={}, headers=AUTH)
        assert resp.status == 202


@pytest.mark.anyio
async def test_only_a_request_that_would_run_reaches_the_counter(
    monkeypatch, tmp_path
) -> None:
    """Capped already: a bad credential, a filtered event and a bad body get
    their usual answers, so none of them learns the counter's state."""
    dispatcher, _group, _runs, _ = _dispatcher()
    hook = WebhookConfig.model_validate(_hook_raw(max_runs_per_day=1))
    now = _utc(1, 0)
    app = _app(dispatcher, monkeypatch, now, max_runs_per_day=1, event_filter="push")
    push = {**AUTH, "X-GitHub-Event": "push"}
    async with TestClient(TestServer(app)) as cli:

        async def probe() -> list[tuple[int, str]]:
            out = []
            for headers, body in (
                ({"Authorization": "Bearer wrong", "X-GitHub-Event": "push"}, b"{}"),
                ({"X-GitHub-Event": "push"}, b"{}"),
                ({**AUTH, "X-GitHub-Event": "ping"}, b"{}"),
                (push, b"{bad"),
            ):
                resp = await cli.post("/hooks/w", data=body, headers=headers)
                out.append((resp.status, await resp.text()))
            return out

        before = await probe()
        local = now.astimezone(MELBOURNE)
        assert caps.runs_today(hook, local) == 0
        assert not (tmp_path / caps.STATE_FILENAME).exists()
        assert (await cli.post("/hooks/w", json={}, headers=push)).status == 202
        assert (await cli.post("/hooks/w", json={}, headers=push)).status == 200
        assert await probe() == before
        assert [status for status, _ in before] == [401, 401, 200, 400]
        assert caps.runs_today(hook, local) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case", ["refused", "announce", "raises", "not_started", "blocked"]
)
async def test_webhook_slot_is_returned(monkeypatch, tmp_path, case: str) -> None:
    monkeypatch.setattr("untether.triggers.dispatcher.SEND_RETRY_DELAYS", ())
    dispatcher, group, _runs, _ = _dispatcher(
        _Transport(fail=case == "announce", raises=case == "raises"),
        refuse=case == "refused",
        spawns={"not_started": (), "blocked": (True, False)}.get(case, (True,)),
    )
    app = _app(dispatcher, monkeypatch, _utc(1, 0), max_runs_per_day=1)
    async with TestClient(TestServer(app)) as cli:
        resp = await cli.post("/hooks/w", json={}, headers=AUTH)
        assert resp.status == 202
        await _settle()
        await group.run_all()
    assert _state(tmp_path)["webhook:w"]["runs"] == 0


@pytest.mark.anyio
async def test_cancelled_webhook_dispatch_gives_the_slot_back(
    monkeypatch, tmp_path
) -> None:
    dispatcher, group, _runs, _ = _dispatcher()

    async def send(**_kw: Any) -> Any:
        await asyncio.Event().wait()

    monkeypatch.setattr(dispatcher.transport, "send", send)
    app = _app(dispatcher, monkeypatch, _utc(1, 0), max_runs_per_day=1)
    async with TestClient(TestServer(app)) as cli:
        assert (await cli.post("/hooks/w", json={}, headers=AUTH)).status == 202
        await _settle()
        assert _state(tmp_path)["webhook:w"]["runs"] == 1
        [task] = [t for t in asyncio.all_tasks() if "_run_agent" in repr(t.get_coro())]
        task.cancel()
        await _settle()
        assert task.cancelled()
    assert group.tasks == []
    assert _state(tmp_path)["webhook:w"]["runs"] == 0


@pytest.mark.anyio
async def test_webhook_refund_after_midnight_leaves_the_new_day(
    monkeypatch, tmp_path
) -> None:
    """A dispatch still announcing at midnight fails after the new day's
    first run: the new day's count stays at one."""
    transport = _Transport(fail=True)
    monkeypatch.setattr("untether.triggers.dispatcher.SEND_RETRY_DELAYS", ())
    dispatcher, _group, _runs, _ = _dispatcher(transport)
    holding, release = asyncio.Event(), asyncio.Event()
    real = transport.send

    async def send(**kw: Any) -> Any:
        if not holding.is_set():
            holding.set()
            await release.wait()
            return None
        transport.fail = False
        return await real(**kw)

    monkeypatch.setattr(transport, "send", send)
    clock = [_utc(1, 23, 59)]
    app = _app(dispatcher, monkeypatch, clock[0], max_runs_per_day=1, timezone="UTC")
    monkeypatch.setattr("untether.triggers.server._utc_now", lambda: clock[0])
    async with TestClient(TestServer(app)) as cli:
        assert (await cli.post("/hooks/w", json={}, headers=AUTH)).status == 202
        await asyncio.wait_for(holding.wait(), 5)
        clock[0] = _utc(2, 0)
        assert (await cli.post("/hooks/w", json={}, headers=AUTH)).status == 202
        release.set()
        await _settle()
        assert _state(tmp_path)["webhook:w"]["runs"] == 1
        assert (await cli.post("/hooks/w", json={}, headers=AUTH)).status == 200


# ── a real task group, and a run that suspends before its engine starts ───


def _slow_run_job(dispatcher: TriggerDispatcher, reports: tuple[bool, ...]) -> list:
    """Like the real ``run_job``, which looks up its folder in a thread first:
    whoever started it has moved on by the time the engine launches. (``asyncio.sleep``: the scheduler harness
    replaces ``anyio.sleep``.)"""
    runs: list[str] = []

    async def run_job(_chat: int, _msg: int, text: str, *_a: Any, on_spawn: Any):
        await asyncio.sleep(0.01)
        for spawned in reports:
            on_spawn(spawned)
            await asyncio.sleep(0.01)
        runs.append(text)

    dispatcher.run_job = run_job
    return runs


@pytest.mark.anyio
@pytest.mark.parametrize("parallel", [False, True])
async def test_webhook_cap_holds_while_runs_are_starting(
    monkeypatch, tmp_path: Path, parallel: bool
) -> None:
    dispatcher, _group, _runs, _ = _dispatcher()
    runs = _slow_run_job(dispatcher, (True,))
    app = _app(dispatcher, monkeypatch, _utc(1, 0), max_runs_per_day=2)
    async with TestClient(TestServer(app)) as cli, anyio.create_task_group() as tg:
        dispatcher.task_group = tg

        async def post() -> int:
            return (await cli.post("/hooks/w", json={}, headers=AUTH)).status

        if parallel:
            got = list(await asyncio.gather(*(post() for _ in range(5))))
        else:
            got = []
            for _ in range(5):
                got.append(await post())
                await anyio.sleep(0.005)  # its dispatch task has finished
    assert sorted(got) == [200] * 3 + [202] * 2
    assert len(runs) == 2
    assert _state(tmp_path)["webhook:w"]["runs"] == 2


@pytest.mark.anyio
async def test_a_refused_webhook_run_gives_back_one_slot_once(
    monkeypatch, tmp_path: Path
) -> None:
    """Two runs hold slots; the one a pre-spawn guard refuses returns its own
    and not the other's."""
    dispatcher, _group, _runs, _ = _dispatcher()
    app = _app(dispatcher, monkeypatch, _utc(1, 0), max_runs_per_day=2)
    given_back: list[int] = []
    real = caps._save

    def save() -> None:
        given_back.append(caps._records["webhook:w"].runs)
        real()

    monkeypatch.setattr(caps, "_save", save)
    async with TestClient(TestServer(app)) as cli:
        for reports in ((True,), (True, False)):
            _slow_run_job(dispatcher, reports)
            async with anyio.create_task_group() as tg:
                dispatcher.task_group = tg
                resp = await cli.post("/hooks/w", json={}, headers=AUTH)
                assert resp.status == 202
                await anyio.sleep(0.005)
    assert given_back == [1, 2, 1]
    assert _state(tmp_path)["webhook:w"]["runs"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize("reports", [(True,), (True, False), ()])
async def test_cron_cap_holds_while_runs_are_starting(
    monkeypatch, tmp_path: Path, reports: tuple[bool, ...]
) -> None:
    dispatcher, _group, _runs, _ = _dispatcher()
    _slow_run_job(dispatcher, reports)
    ticks = [_utc(1, 9, minute) for minute in range(3)]
    async with anyio.create_task_group() as tg:
        dispatcher.task_group = tg
        manager = _manager({"max_runs_per_day": 1})
        await _drive_scheduler(monkeypatch, manager, dispatcher, ticks)
    assert _outcomes(tmp_path) == ["capped"] * 2
    assert _state(tmp_path)["cron:c"]["runs"] == int(reports == (True,))


@pytest.mark.parametrize("cut_first", [False, True])
def test_consumed_one_shot_stays_consumed_in_either_order(cut_first: bool) -> None:
    """Its run is cut short before or after the scheduler marks it fired."""
    cron = _cron(**_DEFER, max_runs_per_day=1)
    caps.gate(cron, _utc(2, 5))
    slot = caps.gate(cron, _utc(2, 7)).slot
    steps = [
        lambda: caps.refund(slot, cancelled=True),
        lambda: caps.forget_owed(slot),
    ]
    for step in steps if cut_first else reversed(steps):
        step()
    assert not caps.owed_run_due(cron, _utc(2, 8))
    assert caps.runs_today(cron, _utc(2, 8)) == 0


# ── the running bot ───────────────────────────────────────────────────────


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("case", "runs"),
    [
        ("runs", 1),
        ("drain", 0),
        # Refused by a pre-spawn guard: RAM, concurrency, an old CLI and so on.
        ("blocked", 0),
        # On hold for RAM: /cancel, then a restart that cuts the hold short.
        ("cancel_on_hold", 0),
        ("killed_on_hold", 0),
    ],
)
async def test_real_run_job_counts_only_a_launched_engine(
    monkeypatch, tmp_path: Path, case: str, runs: int
) -> None:
    """The cap notice goes to the admin DMs only, silently."""
    from dataclasses import replace

    from tests.test_telegram_bridge import (
        _679_waiting_poller,
        _894_cfg,
        run_main_loop,
    )
    from untether.model import CompletedEvent
    from untether.runner import PRESPAWN_BLOCKED_KEY

    cron = {
        "id": "c",
        "schedule": "0 0 1 1 *",
        "prompt": "hi",
        "max_runs_per_day": 1,
        "chat_id": -100555,
        "timezone": "UTC",
    }
    cfg = replace(
        _894_cfg(tmp_path, trigger_config={"enabled": True, "crons": [cron]}),
        allowed_user_ids=(77,),
    )
    runner: Any = cfg.runtime.resolve_runner(resume_token=None, engine_override=None)
    runner = runner.runner
    if case == "blocked":

        async def refuse(_prompt: str, _resume: Any) -> Any:
            yield CompletedEvent(
                engine=runner.engine,
                ok=False,
                answer="",
                error="too many runs",
                usage={PRESPAWN_BLOCKED_KEY: "concurrency"},
            )

        monkeypatch.setattr(runner, "run", refuse)
    on_hold = anyio.Event()

    async def hold(*_a: Any, running_task: Any, **_kw: Any) -> None:
        on_hold.set()
        if case == "cancel_on_hold":
            running_task.cancel_requested.set()
        elif case == "killed_on_hold":
            await anyio.sleep_forever()

    monkeypatch.setattr("untether.runner_bridge._hold_for_ram", hold)
    done = anyio.Event()
    counted: list[int] = []
    reports: list[bool] = []

    async def drive(manager: TriggerManager, dispatcher: TriggerDispatcher) -> None:
        cron_cfg = manager.crons[0]
        real = dispatcher.run_job

        async def run_job(*args: Any, on_spawn: Any) -> None:
            def report(spawned: bool) -> None:
                reports.append(spawned)
                on_spawn(spawned)

            await real(*args, on_spawn=report)

        dispatcher.run_job = run_job
        gate = caps.gate(cron_cfg, _utc(1, 9))
        with monkeypatch.context() as patch:
            if case == "drain":
                patch.setattr("untether.shutdown.is_shutting_down", lambda: True)
            async with anyio.create_task_group() as tg:
                dispatcher.task_group = tg
                assert await dispatcher.dispatch_cron(cron_cfg, slot=gate.slot) is True
                if case == "killed_on_hold":
                    await on_hold.wait()
                    tg.cancel_scope.cancel()
        assert on_hold.is_set() is (case != "drain")
        counted.append(caps.runs_today(cron_cfg, _utc(1, 9)))
        async with anyio.create_task_group() as tg:
            dispatcher.task_group = tg
            dispatcher.skip(cron_cfg, caps.Gate("capped", notify=True), None)
        done.set()

    async def no_server(*_a: Any) -> None:
        return None

    monkeypatch.setattr("untether.triggers.cron.run_cron_scheduler", drive)
    monkeypatch.setattr("untether.triggers.server.run_webhook_server", no_server)
    with anyio.fail_after(10):
        await run_main_loop(cfg, _679_waiting_poller(done), watch_config=False)
    assert counted == [runs]
    assert reports == {
        "runs": [True],
        "blocked": [True, False],
        "cancel_on_hold": [False],
    }.get(case, [])
    assert len(getattr(runner, "calls", [])) == (case == "runs")
    sent = cfg.exec_cfg.transport.send_calls  # type: ignore[attr-defined]
    notices = [c for c in sent if "daily limit" in c["message"].text]
    assert [c["channel_id"] for c in notices] == [77]
    assert notices[0]["options"].notify is False
    assert "cron:c reached its daily limit of 1 run." in notices[0]["message"].text


@pytest.mark.anyio
async def test_counts_load_at_startup_and_a_reload_forgets_removed_triggers(
    monkeypatch, tmp_path: Path
) -> None:
    from tests.test_telegram_bridge import (
        _894_TRIGGERS_ON,
        _894_cfg,
        _894_run_with_reload,
    )

    async def idle(*_a: Any) -> None:
        return None

    monkeypatch.setattr("untether.triggers.cron.run_cron_scheduler", idle)
    monkeypatch.setattr("untether.triggers.server.run_webhook_server", idle)
    record = {"day": "2026-04-01", "runs": 3, "noticed": True, "owed": False}
    keys = ("cron:probe", "cron:old", "cron:never")
    (tmp_path / caps.STATE_FILENAME).write_text(
        json.dumps({"version": 1, "triggers": dict.fromkeys(keys, record)})
    )
    crons = [
        {"id": i, "schedule": "0 0 1 1 *", "prompt": "hi"} for i in ("probe", "old")
    ]
    cfg = _894_cfg(tmp_path, trigger_config={"enabled": True, "crons": crons})
    with capture_logs() as logs:
        await _894_run_with_reload(monkeypatch, cfg, _894_TRIGGERS_ON)
    pruned = [e["dropped"] for e in logs if e["event"] == "triggers.caps.pruned"]
    assert pruned == [["cron:never"], ["cron:old"]]
    assert _state(tmp_path) == {"cron:probe": record}
