"""#1694: hold cron / webhook Claude runs while Claude's own usage limit is
in force, instead of spawning one per fire to be refused until the reset.

The hold is set only from the CLI's native ``rate_limit_event``
(``status: "rejected"`` + ``resetsAt``), cleared at ``resetsAt`` or by any
successful result, and read only by the trigger dispatcher.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from structlog.testing import capture_logs

import untether.runners.claude as claude_runner
from tests.telegram_fakes import FakeTransport
from untether.context import RunContext
from untether.runners.claude import (
    ClaudeStreamState,
    translate_claude_event,
    usage_hold,
)
from untether.schemas import claude as claude_schema
from untether.telegram.budget_notice import skip_if_usage_held


def _rate_limit_line(
    *,
    status: str = "rejected",
    window: str = "seven_day",
    resets_at: float | None = None,
    overage: bool = False,
) -> str:
    """The real event shape (nsd 2026-12-20, CLI 2.1.3xx): ``seven_day``
    rejected with a ``resetsAt`` days ahead."""
    info: dict[str, object] = {
        "status": status,
        "rateLimitType": window,
        "overageStatus": "rejected",
        "overageDisabledReason": "out_of_credits",
        "isUsingOverage": overage,
        "unifiedWindows": {
            "five_hour": {"utilization": 0.41, "resetsAt": time.time() + 3600},
            "seven_day": {"utilization": 1.0, "resetsAt": resets_at},
        },
    }
    if resets_at is not None:
        info["resetsAt"] = resets_at
    return json.dumps(
        {
            "type": "rate_limit_event",
            "rate_limit_info": info,
            "uuid": "0b6c1d2e-aaaa-bbbb-cccc-1234567890ab",
            "session_id": "681bd6d5-aaaa-bbbb",
        }
    )


def _replay(line: str, state: ClaudeStreamState | None = None) -> ClaudeStreamState:
    state = state or ClaudeStreamState()
    translate_claude_event(
        claude_schema.decode_stream_json_line(line),
        title="claude",
        state=state,
        factory=state.factory,
    )
    return state


def _result(*, is_error: bool) -> str:
    return json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "duration_ms": 900,
            "duration_api_ms": 800,
            "is_error": is_error,
            "num_turns": 1,
            "session_id": "681bd6d5-aaaa-bbbb",
            "result": (
                "You've hit your weekly limit · resets Dec 23, 8am "
                "(Australia/Melbourne)"
                if is_error
                else "done"
            ),
            "total_cost_usd": 0.01,
        }
    )


def _cron() -> RunContext:
    return RunContext(project="nsd", trigger_source="cron:websites-daily")


def test_rejected_event_arms_the_hold_with_its_own_reset() -> None:
    resets_at = time.time() + 2.5 * 86400
    with capture_logs() as logs:
        _replay(_rate_limit_line(resets_at=resets_at))
    hold = usage_hold()
    assert hold is not None
    assert hold[0] == resets_at
    assert hold[1] == "7-day"
    assert hold[2]  # host-local clock, e.g. "Wed 08:00 AEDT"
    assert any(e["event"] == "claude.usage_hold.armed" for e in logs)


def test_five_hour_window_holds_too() -> None:
    _replay(_rate_limit_line(window="five_hour", resets_at=time.time() + 3600))
    hold = usage_hold()
    assert hold is not None and hold[1] == "5h"


def test_later_reset_wins() -> None:
    soon, later = time.time() + 3600, time.time() + 86400
    state = _replay(_rate_limit_line(window="seven_day", resets_at=later))
    _replay(_rate_limit_line(window="five_hour", resets_at=soon), state)
    hold = usage_hold()
    assert hold is not None and hold[0] == later


@pytest.mark.parametrize(
    ("kwargs", "why"),
    [
        ({"status": "allowed"}, "a snapshot, not a refusal"),
        ({"status": "allowed_warning"}, "a heads-up only"),
        ({"window": "seven_day_opus"}, "other models still run"),
        ({"window": "seven_day_sonnet"}, "other models still run"),
        ({"window": "overage"}, "the plan itself still runs"),
        ({"overage": True}, "paid extra usage covers it"),
        ({"resets_at": None}, "no native reset to hold until"),
        ({"resets_at": -60.0}, "a stale rejection"),
    ],
)
def test_no_hold_without_an_account_wide_native_reset(
    kwargs: dict[str, object], why: str
) -> None:
    resets_at = kwargs.pop("resets_at", time.time() + 86400)
    if isinstance(resets_at, float) and resets_at < 0:
        resets_at = time.time() + resets_at
    _replay(_rate_limit_line(resets_at=resets_at, **kwargs))  # type: ignore[arg-type]
    assert usage_hold() is None, why


def test_successful_result_clears_the_hold_and_an_error_keeps_it() -> None:
    state = _replay(_rate_limit_line(resets_at=time.time() + 86400))
    _replay(_result(is_error=True), state)
    assert usage_hold() is not None
    with capture_logs() as logs:
        _replay(_result(is_error=False), ClaudeStreamState())
    assert usage_hold() is None
    assert any(
        e["event"] == "claude.usage_hold.cleared" and e["reason"] == "run_succeeded"
        for e in logs
    )


def test_hold_clears_itself_at_the_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    resets_at = time.time() + 3600
    _replay(_rate_limit_line(resets_at=resets_at))
    assert usage_hold() is not None
    monkeypatch.setattr(claude_runner.time, "time", lambda: resets_at + 1)
    assert usage_hold() is None
    assert claude_runner._USAGE_HOLD == {}


@pytest.mark.anyio
async def test_held_cron_is_skipped_with_one_notice_per_chat_per_hold() -> None:
    _replay(_rate_limit_line(resets_at=time.time() + 86400))
    transport = FakeTransport()
    with capture_logs() as logs:
        for _ in range(3):
            assert await skip_if_usage_held(
                transport, chat_id=-100, context=_cron(), engine="claude"
            )
        # A cron in another chat: that chat hears once too.
        assert await skip_if_usage_held(
            transport, chat_id=-200, context=_cron(), engine="claude"
        )
    assert [c["channel_id"] for c in transport.send_calls] == [-100, -200]
    text = transport.send_calls[0]["message"].text
    assert "Skipped cron:websites-daily" in text
    assert "7-day usage limit" in text
    assert "messages you send still run" in text
    assert transport.send_calls[0]["options"].notify is False
    skipped = [e for e in logs if e["event"] == "claude.usage_hold.run_skipped"]
    assert [e["notice_sent"] for e in skipped] == [True, False, False, True]


@pytest.mark.anyio
async def test_a_new_hold_gets_a_new_notice() -> None:
    transport = FakeTransport()
    _replay(_rate_limit_line(window="five_hour", resets_at=time.time() + 3600))
    await skip_if_usage_held(transport, chat_id=-100, context=_cron(), engine="claude")
    _replay(_result(is_error=False))  # cleared by a success
    _replay(_rate_limit_line(resets_at=time.time() + 86400))
    await skip_if_usage_held(transport, chat_id=-100, context=_cron(), engine="claude")
    assert len(transport.send_calls) == 2


@pytest.mark.anyio
async def test_no_hold_or_other_engine_runs_normally() -> None:
    transport = FakeTransport()
    assert not await skip_if_usage_held(
        transport, chat_id=-100, context=_cron(), engine="claude"
    )
    _replay(_rate_limit_line(resets_at=time.time() + 86400))
    for engine in ("codex", "opencode", "pi", "antigravity"):
        assert not await skip_if_usage_held(
            transport, chat_id=-100, context=_cron(), engine=engine
        )
    assert transport.send_calls == []


@pytest.mark.anyio
async def test_dispatcher_refuses_a_held_cron_before_announcing_it() -> None:
    from untether.triggers.dispatcher import DISPATCH_REFUSED, TriggerDispatcher
    from untether.triggers.settings import CronConfig

    _replay(_rate_limit_line(resets_at=time.time() + 86400))
    transport = FakeTransport()
    ran: list[object] = []

    async def run_job(*args: object, **kwargs: object) -> None:
        ran.append(args)

    async def check(chat_id: int, context: RunContext, engine: str | None) -> bool:
        return await skip_if_usage_held(
            transport, chat_id=chat_id, context=context, engine=engine or "claude"
        )

    dispatcher = TriggerDispatcher(
        run_job=run_job,
        transport=transport,
        default_chat_id=-100,
        task_group=None,  # type: ignore[arg-type]  # never reached
        budget_check=check,
    )
    cron = CronConfig(id="websites-daily", schedule="0 7 * * *", prompt="go")
    assert await dispatcher.dispatch_cron(cron) == DISPATCH_REFUSED
    assert ran == []
    assert len(transport.send_calls) == 1  # the hold notice, no announcement


def test_only_the_trigger_gate_reads_the_hold() -> None:
    """Attended runs are never held: the hold's only reader is the trigger
    dispatcher's pre-spawn check (a person may want to try, or has switched
    accounts)."""
    src = Path(claude_runner.__file__).resolve().parents[1]
    readers = sorted(
        str(p.relative_to(src))
        for p in src.rglob("*.py")
        if "usage_hold()" in p.read_text(encoding="utf-8") and p.name != "claude.py"
    )
    assert readers == ["telegram/budget_notice.py"]
