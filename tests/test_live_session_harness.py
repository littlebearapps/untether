"""#776 end to end: a REAL ``handle_message`` + REAL ``ClaudeRunner`` against
the control-channel fake ``tests/fake_clis/fake_claude_live.py``.

Proves post-result turns reach Telegram as their own messages (phase 04).
"""

from __future__ import annotations

import contextlib
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from structlog.testing import capture_logs

from tests.telegram_fakes import FakeTransport
from tests.test_live_session_bridge import _tap_cancel
from untether.markdown import MarkdownPresenter
from untether.runner_bridge import (
    ExecBridgeConfig,
    IncomingMessage,
    RunningTask,
    handle_message,
)
from untether.runners import claude as claude_mod
from untether.runners.claude import ClaudeRunner
from untether.session_quarantine import (
    QuarantineStore,
    get_quarantine_store,
    set_quarantine_store,
)
from untether.settings import ProgressSettings, WatchdogSettings
from untether.telegram.bridge import TelegramPresenter
from untether.transport import MessageRef, RenderedMessage

pytestmark = pytest.mark.anyio

FAKE_CLI = Path(__file__).parent / "fake_clis" / "fake_claude_live.py"
_ENV = (
    "FAKE_CLAUDE_SCENARIO",
    "FAKE_CLAUDE_WAKE_S",
    "FAKE_CLAUDE_TASK_END",
    "FAKE_CLAUDE_ACK_TOOL",
    "FAKE_CLAUDE_EOF_MODE",
    "FAKE_CLAUDE_WAKE_FILE",  # #1877
    "FAKE_CLAUDE_WORK_ENDS_FILE",  # #1877
    "FAKE_CLAUDE_SIGINT_RC",
    # #684
    "FAKE_CLAUDE_CANCEL_AFTER_S",
    "FAKE_CLAUDE_AFTER_CANCEL_S",
    # #900
    "FAKE_CLAUDE_ERROR_TEXT",
    "FAKE_CLAUDE_WAKE_OK",
    # #921: hold the first turn open while a follow-up waits to be injected.
    "FAKE_CLAUDE_RESULT_DELAY_S",
    # #928
    "FAKE_CLAUDE_NO_QUERY_INIT",
    # #1001
    "FAKE_CLAUDE_DEATH",
    # #1732
    "FAKE_CLAUDE_START_LAG_S",
    "FAKE_CLAUDE_FOLLOWUP_WORK_S",
    "FAKE_CLAUDE_STDIN_LOG",
)


class _OrderedTransport(FakeTransport):
    """FakeTransport that also keeps one ordered log of sends and edits."""

    def __init__(self) -> None:
        super().__init__()
        self.log: list[tuple[str, str, Any]] = []

    async def send(self, *, channel_id, message, options=None):  # type: ignore[override]
        ref = await super().send(
            channel_id=channel_id, message=message, options=options
        )
        self.log.append(("send", message.text, options))
        return ref

    async def edit(self, *, ref, message, wait=True):  # type: ignore[override]
        self.log.append(("edit", message.text, None))
        return await super().edit(ref=ref, message=message, wait=wait)


class _LiveRunner(ClaudeRunner):
    _live_poll_s = 0.05
    _live_close_grace_s = 2.0

    def env(self, *, state: Any) -> dict[str, str] | None:
        base = super().env(state=state) or {}
        for key in _ENV:
            if key in os.environ:
                base[key] = os.environ[key]
        return base


def _progress(monkeypatch: pytest.MonkeyPatch, **values: Any) -> None:
    import untether.runner_bridge as bridge_mod

    settings = ProgressSettings(**values)
    monkeypatch.setattr(bridge_mod, "_load_progress_settings", lambda: settings)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    # The rc11/rc12 assertions below predate the #777 status message and the
    # #785 wake-ack consolidation: pin both off (= rc12 delivery) unless a
    # test opts in via ``_progress``.
    _progress(monkeypatch, show_background_tasks=False, consolidate_wake_turns=False)
    set_quarantine_store(QuarantineStore(tmp_path / "q.json"))
    yield
    set_quarantine_store(None)
    for key in _ENV:
        os.environ.pop(key, None)


def _watchdog(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> None:
    values = {"post_result_limbo_grace": 0.4, **overrides}
    watchdog = WatchdogSettings.model_construct(
        **{**WatchdogSettings().model_dump(), **values}
    )
    monkeypatch.setattr(
        claude_mod,
        "load_settings_if_exists",
        lambda *a, **k: (SimpleNamespace(watchdog=watchdog), Path("x")),
    )


async def _drive(
    scenario: str,
    *,
    wake_s: float = 0.3,
    running_tasks: dict[MessageRef, RunningTask] | None = None,
    timeout: float = 25.0,
    timings: dict[str, float] | None = None,
) -> _OrderedTransport:
    os.environ["FAKE_CLAUDE_SCENARIO"] = scenario
    os.environ["FAKE_CLAUDE_WAKE_S"] = str(wake_s)
    transport = _OrderedTransport()
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )
    runner = _LiveRunner(claude_cmd=str(FAKE_CLI), permission_mode="bypassPermissions")
    # Slots dataclass: timing knobs must be set on the instance.
    for name, value in (timings or {}).items():
        setattr(runner, name, value)
    with anyio.fail_after(timeout):
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
            resume_token=None,
            running_tasks=running_tasks,
        )
    return transport


def _texts(transport: FakeTransport) -> list[str]:
    return [c["message"].text for c in transport.send_calls]


async def test_wake_turn_sends_new_final_with_bell_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _watchdog(monkeypatch)
    transport = await _drive("bg_bash_wake")
    log = transport.log
    first = next(i for i, (_, t, _) in enumerate(log) if "waiting" in t)
    wake = next(i for i, (_, t, _) in enumerate(log) if "GOT: BG-FINISHED" in t)
    # Turn 1's final lands first (#591: at result time, not at exit) and the
    # wake turn is a separate, later *new* message.
    assert first < wake
    kind, text, options = log[wake]
    assert kind == "send"
    assert "Background task finished" in text and "bg b1" in text
    # Anchored under the user's original message.
    assert options.reply_to.message_id == 10


async def test_short_wake_turn_sends_final_only_no_progress_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _watchdog(monkeypatch)
    transport = await _drive("bg_bash_wake")
    # initial progress (turn-1 final edits it) + the wake final. No progress
    # message for a short, tool-less wake turn.
    assert [t for k, t, _ in transport.log if k == "send"][1:] == [
        t for k, t, _ in transport.log if k == "send" and "GOT: BG-FINISHED" in t
    ]
    assert len(transport.send_calls) == 2


async def test_wake_turn_final_notify_true_monitor_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _watchdog(monkeypatch)
    transport = await _drive("monitor_ticks")
    by_text = {c["message"].text: c for c in transport.send_calls}
    tick1 = next(c for t, c in by_text.items() if "TICK 1" in t)
    tick3 = next(c for t, c in by_text.items() if "TICK 3" in t)
    assert tick1["options"].notify is False  # Monitor tick: silent
    assert tick3["options"].notify is True  # the stream ended: task finished


async def test_tool_using_wake_turn_gets_progress_then_final(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _watchdog(monkeypatch)
    running_tasks: dict[MessageRef, RunningTask] = {}
    transport = await _drive("bg_agent_wake", running_tasks=running_tasks)
    texts = _texts(transport)
    assert any("REPORT: all good" in t for t in texts)
    # initial progress (edited into turn 1's final), wake progress, wake
    # final.
    assert len(transport.send_calls) == 3
    wake_progress_ref = transport.send_calls[1]["ref"]
    # The wake final replaced its progress message (the Telegram client
    # deletes the replaced message; FakeTransport just records it).
    wake_final = next(
        c for c in transport.send_calls if "REPORT: all good" in c["message"].text
    )
    assert wake_final["options"].replace == wake_progress_ref
    # Every alias for the live run was released at the end.
    assert running_tasks == {}


async def test_wake_turn_pair_one_push_and_real_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#785 end to end: the CLI answers a background agent's result in a
    turn that opens before any task event names it, then again once the
    task's notification lands. The first final carries the task's header
    (not "Claude continued") and pushes; the second doesn't push; the
    subagent-owned task never labels anything."""
    _watchdog(monkeypatch)
    os.environ["FAKE_CLAUDE_TASK_END"] = "mid"
    transport = await _drive("agent_wake_unknown_first")
    sends = transport.send_calls
    first = next(c for c in sends if "The sweep is back" in c["message"].text)
    second = next(c for c in sends if "The sweep has finished" in c["message"].text)
    assert "Background task finished — bg a1" in first["message"].text
    assert "Claude continued" not in first["message"].text
    assert first["options"].notify is True
    assert "Background task finished — bg a1" in second["message"].text
    assert second["options"].notify is False
    assert not any("Inspect nested agents" in c["message"].text for c in sends)


async def test_wake_turn_final_shows_turn_complete_not_its_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#798 end to end: turn 1's final and the wake turn's final both carry
    the #333 "✓ turn complete" marker; the wake turn's in-flight progress
    message never does."""
    from untether.model import TURN_COMPLETE_MARKER

    _watchdog(monkeypatch)
    transport = await _drive("bg_agent_wake")
    turn1_final = [
        c for c in transport.edit_calls if "agent started" in c["message"].text
    ]
    assert turn1_final and TURN_COMPLETE_MARKER in turn1_final[-1]["message"].text
    wake_progress_ref = transport.send_calls[1]["ref"]
    wake_progress = [transport.send_calls[1]["message"].text] + [
        c["message"].text for c in transport.edit_calls if c["ref"] == wake_progress_ref
    ]
    assert all(TURN_COMPLETE_MARKER not in t for t in wake_progress)
    wake_final = next(
        c for c in transport.send_calls if "REPORT: all good" in c["message"].text
    )
    assert TURN_COMPLETE_MARKER in wake_final["message"].text


async def test_max_hold_sends_closing_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    _watchdog(monkeypatch, post_result_bg_max_hold=0.5)
    transport = await _drive("bg_bash_wake", wake_s=30)
    notices = [t for t in _texts(transport) if "Closing session" in t]
    assert len(notices) == 1
    assert "1 background task still running" in notices[0]
    assert "bg b1" in notices[0] and "Stopping it" in notices[0]
    # #829: the hold counts quiet time; the outcome follows once it exited.
    assert "with no progress for" in notices[0]
    assert "reply to continue" not in notices[0].lower()
    closed = [
        c for c in transport.send_calls if "Reply to continue" in c["message"].text
    ]
    assert len(closed) == 1
    assert closed[0]["message"].text.endswith("Reply to continue in the same session.")
    assert closed[0]["options"].notify is False
    texts = _texts(transport)
    assert texts.index(notices[0]) < texts.index(closed[0]["message"].text)


_FAST_CLOSE = {
    "_live_poll_s": 0.05,
    "_live_close_grace_s": 0.5,
    "_live_close_sigint_grace_s": 0.8,
}


async def test_829_agent_close_stopped_by_sigint_offers_same_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B2 end to end: an agent ignores EOF, SIGINT stops it with rc 0 — not
    quarantined, so the user is told the same session continues."""
    _watchdog(monkeypatch, post_result_bg_max_hold=0.5)
    os.environ["FAKE_CLAUDE_EOF_MODE"] = "until_sigint"
    transport = await _drive("bg_agent_silent", timings=_FAST_CLOSE)
    texts = _texts(transport)
    assert any("Closing session" in t and "Stopping it" in t for t in texts)
    assert any(t.endswith("Reply to continue in the same session.") for t in texts)
    assert not any("fresh session" in t for t in texts)


async def test_829_unclean_close_warns_of_a_fresh_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _watchdog(monkeypatch, post_result_bg_max_hold=0.5)
    os.environ["FAKE_CLAUDE_EOF_MODE"] = "until_sigint"
    os.environ["FAKE_CLAUDE_SIGINT_RC"] = "1"
    transport = await _drive("bg_agent_silent", timings=_FAST_CLOSE)
    warning = [c for c in transport.send_calls if "fresh session" in c["message"].text]
    assert len(warning) == 1 and warning[0]["options"].notify is False
    assert not any("Reply to continue" in t for t in _texts(transport))


async def test_887_turn_cut_short_at_the_time_limit_is_explained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#887 end to end: a turn that outlives the session time limit and its
    grace is closed with a notice naming the limit, an error final that says
    Untether closed it, and the continue line — never "/new"."""
    _watchdog(monkeypatch, live_session_max_s=0.5)
    os.environ["FAKE_CLAUDE_RESULT_DELAY_S"] = "20"
    transport = await _drive(
        "followup", timings={**_FAST_CLOSE, "_abs_cap_turn_grace_s": 0.3}
    )
    texts = _texts(transport)
    everything = texts + [c["message"].text for c in transport.edit_calls]
    notices = [t for t in texts if "Closing session" in t]
    assert len(notices) == 1
    assert "session time limit" in notices[0] and "turn in progress" in notices[0]
    finals = [t for t in everything if "did not archive or expire" in t]
    assert finals and all("live_session_max_s" in t for t in finals)
    assert any(t.endswith("Reply to continue in the same session.") for t in texts)
    assert texts.index(notices[0]) < next(
        i for i, t in enumerate(texts) if "Reply to continue" in t
    )
    assert not any("/new" in t or "could not be loaded" in t for t in everything)


async def test_887_turn_that_ends_within_the_grace_is_delivered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#887: the time limit passes mid-turn; the turn finishes and its answer
    is delivered, with no closing notice and no error."""
    _watchdog(monkeypatch, live_session_max_s=0.5)
    os.environ["FAKE_CLAUDE_RESULT_DELAY_S"] = "1.5"
    transport = await _drive("followup", timings=_FAST_CLOSE)
    everything = _texts(transport) + [c["message"].text for c in transport.edit_calls]
    assert any("FIRST" in t for t in everything)
    assert not any("Closing session" in t for t in everything)
    assert not any("time limit" in t or "/new" in t for t in everything)


def _summary(logs: list[dict]) -> dict:
    (summary,) = [e for e in logs if e.get("event") == "session.summary"]
    return summary


async def test_1001_external_sigterm_while_idle_is_reported_in_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1001 end to end: an idle session held open by two background tasks
    is SIGTERM'd from outside. The chat gets one pushed notice replying to
    the prompt that launched the work, the status message ends ⏹️ stopped
    (the dying CLI had marked both tasks failed), and ``session.summary``
    is ``ok=False`` with ``exit_cause``."""
    _watchdog(monkeypatch)
    _progress(monkeypatch, show_background_tasks=True)
    os.environ["FAKE_CLAUDE_DEATH"] = "term"
    with capture_logs() as logs:
        transport = await _drive("killed_while_idle", wake_s=1.5)
    died = [
        c for c in transport.send_calls if "ended unexpectedly" in c["message"].text
    ]
    assert len(died) == 1
    assert died[0]["message"].text == (
        "⚠️ The Claude session ended unexpectedly (terminated by SIGTERM / "
        "exit 143) — 2 background tasks were stopped: bg b1, bg b2.\n"
        "↩️ Reply to continue in the same session."
    )
    assert died[0]["options"].notify is True
    assert died[0]["options"].reply_to.message_id == 10
    status = next(
        c for c in transport.send_calls if c["message"].text.startswith("⏳ background")
    )
    final = [
        c["message"].text for c in transport.edit_calls if c["ref"] == status["ref"]
    ][-1]
    assert final.splitlines()[0] == (
        "⏹️ background tasks ended · 2 stopped (session ended unexpectedly)"
    )
    assert "❌" not in final and "failed" not in final
    assert "⏹️ bg b1 stopped" in final and "⏹️ bg b2 stopped" in final
    summary = _summary(logs)
    assert summary["ok"] is False
    assert summary["exit_cause"] == "external_signal"
    assert summary["cancelled"] is False


async def test_1001_untether_close_keeps_ok_summary_and_no_death_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _watchdog(monkeypatch, post_result_bg_max_hold=0.5)
    with capture_logs() as logs:
        transport = await _drive("killed_while_idle", wake_s=30)
    texts = _texts(transport)
    assert any("Closing session" in t for t in texts)
    assert not any("ended unexpectedly" in t for t in texts)
    summary = _summary(logs)
    assert summary["ok"] is True and "exit_cause" not in summary


async def test_829_idle_close_without_tasks_sends_no_closed_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _watchdog(monkeypatch)
    transport = await _drive("followup", timings={"_live_poll_s": 0.05})
    assert not any("Reply to continue" in t for t in _texts(transport))
    assert not any("fresh session" in t for t in _texts(transport))


class _PerSpawnEnvRunner(_LiveRunner):
    """Hands each spawn its own env overrides, in spawn order (#510)."""

    def env(self, *, state: Any) -> dict[str, str] | None:
        base = super().env(state=state) or {}
        spawn_env: list[dict[str, str]] = self._spawn_env  # type: ignore[attr-defined]
        base.update(spawn_env[self.spawned])  # type: ignore[has-type]
        self.spawned += 1  # type: ignore[has-type]
        return base


async def test_510_concurrent_chats_each_bind_their_own_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#510 D3: two chats share ONE ClaudeRunner. Chat A's first result lands
    after chat B's spawn; A's supplementary ``StartedEvent(meta=complete)``
    must not rebind A's progress to B's stream (which then feeds A's stall
    monitor, wake-up countdowns, ``session.summary`` and auto-continue)."""
    import untether.runner_bridge as bridge_mod

    _watchdog(monkeypatch)
    os.environ["FAKE_CLAUDE_SCENARIO"] = "followup"
    runner = _PerSpawnEnvRunner(
        claude_cmd=str(FAKE_CLI), permission_mode="bypassPermissions"
    )
    runner.spawned = 0  # type: ignore[attr-defined]
    runner._spawn_env = [  # type: ignore[attr-defined]
        {
            "FAKE_CLAUDE_SESSION_ID": "sess-510-a",
            "FAKE_CLAUDE_RESULT_DELAY_S": "1.5",
        },
        {"FAKE_CLAUDE_SESSION_ID": "sess-510-b"},
    ]

    bound: list[tuple[Any, Any]] = []
    real_run = bridge_mod.run_runner_with_cancel

    async def spy(*args: Any, **kwargs: Any) -> Any:
        outcome = await real_run(*args, **kwargs)
        bound.append((outcome, kwargs["edits"]))
        return outcome

    monkeypatch.setattr(bridge_mod, "run_runner_with_cancel", spy)
    transport = _OrderedTransport()
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )

    async def chat(channel_id: int) -> None:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=channel_id, message_id=10, text="go"),
            resume_token=None,
        )

    with anyio.fail_after(25):
        async with anyio.create_task_group() as tg:
            tg.start_soon(chat, 123)
            while runner.spawned < 1:  # type: ignore[attr-defined]
                await anyio.sleep(0.02)
            # Let A's init land so A is bound before B spawns.
            await anyio.sleep(0.3)
            tg.start_soon(chat, 456)

    assert len(bound) == 2
    sessions = set()
    for outcome, edits in bound:
        assert outcome.resume is not None
        assert edits.stream is not None
        assert edits.stream.found_session is not None
        assert edits.stream.found_session.value == outcome.resume.value
        sessions.add(outcome.resume.value)
    assert sessions == {"sess-510-a", "sess-510-b"}


async def test_777_status_message_opens_after_answer_and_finalises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#777 end to end: after the run's answer, live background work gets ONE
    silent status message (replying to the prompt that launched it), edited
    in place and finalised once the task has finished."""
    _watchdog(monkeypatch)
    _progress(monkeypatch, show_background_tasks=True)
    transport = await _drive("bg_agent_wake")
    sends = transport.send_calls
    answer = next(i for i, c in enumerate(transport.log) if "agent started" in c[1])
    status_idx = next(
        i
        for i, (kind, text, _) in enumerate(transport.log)
        if kind == "send" and text.startswith("⏳ background (1)")
    )
    assert answer < status_idx
    status = next(c for c in sends if c["message"].text.startswith("⏳ background"))
    assert status["options"].notify is False
    assert status["options"].reply_to.message_id == 10
    assert "🤖 bg a1" in status["message"].text
    # Exactly one status message; its last edit is the finalised form.
    assert sum(c["message"].text.startswith("⏳ background") for c in sends) == 1
    final = [
        c["message"].text for c in transport.edit_calls if c["ref"] == status["ref"]
    ][-1]
    assert final.splitlines()[0] == "✅ background task done"
    assert "✅ bg a1 ·" in final
    # The wake turn's report still arrives as its own message.
    assert any("REPORT: all good" in c["message"].text for c in sends)


# ── #812: hooks ─────────────────────────────────────────────────────────────


async def test_812_hook_flood_no_progress_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """40 PreToolUse/PostToolUse started/response pairs around one tool call:
    the hook frames produce no UntetherEvents, so no progress row, no edit
    and no message mentions them — only the real tool and the answer."""
    _watchdog(monkeypatch)
    transport = await _drive("hook_flood")
    everything = [t for _, t, _ in transport.log]
    assert any("FLOOD DONE" in t for t in everything)
    for text in everything:
        assert "PreToolUse" not in text
        assert "PostToolUse" not in text
        assert "hook" not in text.lower()
    # initial progress (edited into the final) — nothing else was sent.
    assert len(transport.send_calls) == 1


async def test_812_async_rewake_arrives_as_pushed_hook_feedback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end: the Stop hook outlives the 0.4 s idle grace; the live
    session holds, the rewake turn runs and is delivered as its own pushed
    ``🪝 Hook feedback — Stop`` message quoting the finding."""
    _watchdog(monkeypatch)
    transport = await _drive("async_rewake_idle", wake_s=1.5)
    wake = next(c for c in transport.send_calls if "HOOK: finding" in c["message"].text)
    assert "\N{HOOK} Hook feedback — Stop" in wake["message"].text
    assert wake["options"].notify is True
    assert wake["options"].reply_to.message_id == 10


# ── #383: a queued wake turn after a plan approval starts in plan mode ──────


class _PlanTransport(_OrderedTransport):
    """Taps Approve on the ExitPlanMode keyboard and delivers turn 1's final
    slowly (2 s), so the bridge's on_completed genuinely holds the yield."""

    def __init__(self) -> None:
        super().__init__()
        self.approved: set[str] = set()

    async def _tap_approvals(self, message: Any) -> None:
        # MarkdownPresenter renders no keyboard; tap on the approval's text
        # (the fake's ExitPlanMode request id is fixed).
        from untether.runners.claude import send_claude_control_response

        if "tool: ExitPlanMode" in (message.text or "") and not self.approved:
            self.approved.add("req-epm-1")
            assert "Approve" not in message.text  # the caption, not a button
            assert await send_claude_control_response("req-epm-1", True)

    async def _slow_final(self, message: Any) -> None:
        if "PLANNED" in (message.text or ""):
            await anyio.sleep(2.0)

    async def send(self, *, channel_id, message, options=None):  # type: ignore[override]
        await self._slow_final(message)
        ref = await super().send(
            channel_id=channel_id, message=message, options=options
        )
        await self._tap_approvals(message)
        return ref

    async def edit(self, *, ref, message, wait=True):  # type: ignore[override]
        await self._slow_final(message)
        out = await super().edit(ref=ref, message=message, wait=wait)
        await self._tap_approvals(message)
        return out


class _PlanLiveRunner(_LiveRunner):
    def env(self, *, state: Any) -> dict[str, str] | None:
        base = super().env(state=state) or {}
        for key in (
            "FAKE_CLAUDE_START_MODE",
            "FAKE_CLAUDE_WAKE_AFTER_RESULT_S",
        ):
            if key in os.environ:
                base[key] = os.environ[key]
        return base


async def test_383_queued_wake_with_slow_final_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _watchdog(monkeypatch)
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "plan_approve_queued_wake")
    monkeypatch.setenv("FAKE_CLAUDE_START_MODE", "plan")
    # The bridge consumes the events before the result at its own pace (one
    # run measured ~100 ms), so the wake turn starts 0.5 s after the result:
    # still far inside the 2 s slow final, which a post-yield re-arm misses.
    monkeypatch.setenv("FAKE_CLAUDE_WAKE_AFTER_RESULT_S", "0.5")
    transport = _PlanTransport()
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=False
    )
    runner = _PlanLiveRunner(claude_cmd=str(FAKE_CLI), permission_mode="plan")
    with anyio.fail_after(25.0):
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
            resume_token=None,
        )
    assert transport.approved  # the plan was approved from the keyboard
    wake = [t for k, t, _ in transport.log if k == "send" and "Background task" in t]
    assert wake and "MODE: plan" in wake[-1]
    # Approved (not timed out): the plan was re-shown as approved.
    assert any("Plan (approved)" in t for _, t, _ in transport.log)


# ---------------------------------------------------------------------------
# #684: control_request.unanswerable + withdrawn requests, end to end
# ---------------------------------------------------------------------------


class _RenderLog(_OrderedTransport):
    """Keeps every rendered message (sends and edits) in order."""

    def __init__(self) -> None:
        super().__init__()
        self.rendered: list[Any] = []

    async def send(self, *, channel_id, message, options=None):  # type: ignore[override]
        self.rendered.append(message)
        return await super().send(
            channel_id=channel_id, message=message, options=options
        )

    async def edit(self, *, ref, message, wait=True):  # type: ignore[override]
        self.rendered.append(message)
        return await super().edit(ref=ref, message=message, wait=wait)


class _SwallowingPresenter(TelegramPresenter):
    """A #683-style swallowed keyboard: control rows never reach Telegram
    (the cancel row stays)."""

    def render_progress(self, *args: Any, **kwargs: Any):  # type: ignore[override]
        rendered = super().render_progress(*args, **kwargs)
        markup = rendered.extra.get("reply_markup")
        if isinstance(markup, dict):
            rows = [
                row
                for row in markup.get("inline_keyboard", [])
                if not any(
                    str(b.get("callback_data", "")).startswith(
                        ("claude_control:", "aq:")
                    )
                    for b in row
                )
            ]
            rendered.extra["reply_markup"] = {**markup, "inline_keyboard": rows}
        return rendered


def _fast_684(monkeypatch: pytest.MonkeyPatch, **watchdog: Any) -> None:
    """Tiny tool_timeout and heartbeat so the run-level monitor checks fast."""
    import untether.runner_bridge as bridge_mod

    _watchdog(monkeypatch)
    progress = ProgressSettings.model_construct(
        **{
            **ProgressSettings().model_dump(),
            "heartbeat_interval": 0.05,
            "min_render_interval": 0.0,
            "show_background_tasks": False,
            "consolidate_wake_turns": False,
        }
    )
    monkeypatch.setattr(bridge_mod, "_load_progress_settings", lambda: progress)
    wd = WatchdogSettings.model_construct(
        **{**WatchdogSettings().model_dump(), "tool_timeout": 0.5, **watchdog}
    )
    monkeypatch.setattr(bridge_mod, "_load_watchdog_settings", lambda: wd)
    # #845: a fake that ignores ``interrupt`` falls back quickly.
    monkeypatch.setattr(claude_mod, "INTERRUPT_RESULT_GRACE_S", 0.3)


async def _drive_684(
    scenario: str,
    *,
    presenter: Any = None,
    cancel_after: float | None = None,
    timeout: float = 20.0,
) -> _RenderLog:
    """Drive a Bash-approval scenario (permission_mode=default, #749) through
    the real handle_message; optionally /cancel the run after a delay."""
    from untether.runner_bridge import unique_running_tasks

    os.environ["FAKE_CLAUDE_SCENARIO"] = scenario
    transport = _RenderLog()
    cfg = ExecBridgeConfig(
        transport=transport,
        # TelegramPresenter attaches the approval keyboard (MarkdownPresenter
        # renders none).
        presenter=presenter or TelegramPresenter(),
        final_notify=False,
    )
    runner = _LiveRunner(claude_cmd=str(FAKE_CLI), permission_mode="default")
    running: dict[MessageRef, RunningTask] = {}

    async def _cancel() -> None:
        assert cancel_after is not None
        await anyio.sleep(cancel_after)
        while not running:
            await anyio.sleep(0.02)
        (_, task), *_ = unique_running_tasks(running)
        task.cancel_requested.set()

    with anyio.fail_after(timeout):
        async with anyio.create_task_group() as tg:
            if cancel_after is not None:
                tg.start_soon(_cancel)
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
                resume_token=None,
                running_tasks=running,
            )
    return transport


def _control_cbs(msg: Any) -> frozenset[str]:
    from untether.runner_bridge import control_callbacks_in

    return control_callbacks_in(msg)


def _unanswerable(logs: list[dict]) -> list[dict]:
    return [e for e in logs if e.get("event") == "control_request.unanswerable"]


async def test_684_harness_rendered_keyboard_suppresses_unanswerable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Negative: the approval keyboard is on the progress message, so a wait
    past tool_timeout is a healthy one — ``control_surface_probe`` sees the
    real render."""
    from structlog.testing import capture_logs

    _fast_684(monkeypatch)
    with capture_logs() as logs:
        transport = await _drive_684("control_unanswered", cancel_after=1.5)
    assert any(
        "claude_control:approve:req-unanswered-1" in _control_cbs(m)
        for m in transport.rendered
    )
    assert _unanswerable(logs) == []
    (summary,) = [e for e in logs if e.get("event") == "session.summary"]
    assert summary["unanswerable_control_requests"] == 0


async def test_684_harness_swallowed_keyboard_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forced positive (R15-6e/f are opportunistic live): the keyboard never
    reaches Telegram, so the pending Bash approval is unanswerable."""
    from structlog.testing import capture_logs

    _fast_684(monkeypatch)
    with capture_logs() as logs:
        transport = await _drive_684(
            "control_unanswered", presenter=_SwallowingPresenter(), cancel_after=1.5
        )
    assert not any(_control_cbs(m) for m in transport.rendered)
    (hit,) = _unanswerable(logs)
    assert hit["log_level"] == "warning"
    assert hit["reasons"] == ["no_keyboard"] and hit["kind"] == "tool"
    assert hit["request_id"] == "req-unanswered-1" and hit["live_idle"] is False
    (summary,) = [e for e in logs if e.get("event") == "session.summary"]
    assert summary["unanswerable_control_requests"] == 1


async def test_684_harness_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    from structlog.testing import capture_logs

    _fast_684(monkeypatch, detect_unanswerable_control_requests=False)
    with capture_logs() as logs:
        await _drive_684(
            "control_unanswered", presenter=_SwallowingPresenter(), cancel_after=1.0
        )
    assert _unanswerable(logs) == []


async def test_684_harness_cancel_strips_keyboard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CLI withdraws the request: the progress message is re-rendered
    without the approval keyboard before the turn's answer lands."""
    from structlog.testing import capture_logs

    _fast_684(monkeypatch)
    os.environ["FAKE_CLAUDE_CANCEL_AFTER_S"] = "0.8"
    os.environ["FAKE_CLAUDE_AFTER_CANCEL_S"] = "0.8"
    with capture_logs() as logs:
        transport = await _drive_684("control_cancel")
    with_kb = [i for i, m in enumerate(transport.rendered) if _control_cbs(m)]
    assert with_kb, "the approval keyboard was rendered first"
    later = transport.rendered[with_kb[-1] + 1 :]
    assert any("withdrawn" in m.text and "Stopped." not in m.text for m in later), (
        "a keyboard-free progress render must precede the answer"
    )
    assert any("Stopped." in m.text for m in later)
    # A healthy wait (keyboard on screen), then retired: never unanswerable.
    assert _unanswerable(logs) == []


@pytest.mark.parametrize("slow", ["reader", "bridge"])
async def test_845_cancel_with_pending_approval_sends_native_interrupt(
    monkeypatch: pytest.MonkeyPatch, slow: str
) -> None:
    """#845: /cancel while an approval is pending writes the CLI's native
    ``interrupt``; the CLI withdraws the request (keyboard stripped) and ends
    the turn with ``aborted_tools``, and the idle session then closes its
    stdin — no signal, rendered ``cancelled``.

    #1441: the reader (errored first result) and the bridge (``/cancel``)
    both close it, in either order; the reason is the user's cancel."""
    from structlog.testing import capture_logs

    _fast_684(monkeypatch)
    real_close = claude_mod.close_live_session
    closers: list[str] = []

    async def close(session_id: str, reason: str, **kwargs: Any) -> bool:
        closer = "bridge" if kwargs.get("notice") else "reader"
        if closer == slow:
            await anyio.sleep(0.3)
        won = await real_close(session_id, reason, **kwargs)
        closers.append(f"{closer}:{won}")
        return won

    monkeypatch.setattr(claude_mod, "close_live_session", close)
    with capture_logs() as logs:
        transport = await _drive_684("control_interrupt", cancel_after=1.0)
    events = [e.get("event") for e in logs]
    (sent,) = [e for e in logs if e.get("event") == "claude.interrupt.sent"]
    assert sent["request_id"] == "ut_interrupt_fake-live-session_1"
    tail = " ".join(
        e
        for e in events[events.index("claude.interrupt.sent") :]
        if e not in ("runner.event.cli", "action.recorded")
    )
    assert "claude.interrupt.result" in events, tail
    assert "claude.interrupt.no_result" not in events
    assert "control_request.cancelled_by_cli" in events
    # An errored first result never stays live (#776 review): stdin closes.
    (closed,) = [
        e for e in logs if e.get("event") == "claude.live_session.stdin_closed"
    ]
    assert closers[0] == ("bridge:True" if slow == "reader" else "reader:True")
    assert closed["reason"] == "cancel"
    exited = [
        e for e in logs if e.get("event") == "claude.live_session.lifecycle_exited"
    ]
    assert exited and exited[0]["reason"] == "exited_after_close"
    assert any(_control_cbs(m) for m in transport.rendered)
    assert not _control_cbs(transport.rendered[-1])
    assert "cancelled" in transport.rendered[-1].text


async def test_845_interrupt_without_result_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#845: a CLI that never answers the interrupt within the grace gets
    today's stop path (the run still ends cancelled)."""
    from structlog.testing import capture_logs

    _fast_684(monkeypatch)
    with capture_logs() as logs:
        transport = await _drive_684("control_unanswered", cancel_after=1.0)
    events = [e.get("event") for e in logs]
    assert "claude.interrupt.sent" in events
    assert "claude.interrupt.no_result" in events
    assert "claude.interrupt.result" not in events
    assert "cancelled" in transport.rendered[-1].text


# ── #819: compaction and % ctx end to end ──────────────────────────────────


@pytest.fixture
def _fake_window():
    claude_mod._CONTEXT_WINDOWS["claude-haiku-fake"] = 200_000
    yield
    claude_mod._CONTEXT_WINDOWS.pop("claude-haiku-fake", None)


@pytest.mark.usefixtures("_fake_window")
async def test_819_live_compact_followup_renders_rows_and_final(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``/compact`` follow-up into a live session: its own message, a
    ``done`` final with the compaction body (not an empty ``error``), no
    #596/#631 recovery, and the session stays live for the next follow-up,
    answered in the same process with a lower ``% ctx``."""
    from structlog.testing import capture_logs

    from untether.live_followup import inject_live_followup
    from untether.model import ResumeToken
    from untether.scheduler import ThreadJob, ThreadScheduler

    _watchdog(monkeypatch, post_result_limbo_grace=1.0)
    sid = "fake-live-session"

    async def run_job(job: ThreadJob) -> None:  # pragma: no cover
        raise AssertionError("follow-up should be injected, not resumed")

    def _job(text: str, msg_id: int) -> ThreadJob:
        return ThreadJob(
            chat_id=123,
            user_msg_id=msg_id,
            text=text,
            resume_token=ResumeToken(engine="claude", value=sid),
            progress_ref=MessageRef(channel_id=123, message_id=msg_id + 70),
        )

    async def _wait_idle(turns: int) -> None:
        with anyio.fail_after(20):
            while True:
                live = claude_mod.get_live_session(sid)
                if (
                    live is not None
                    and live.idle
                    and live.state.completed_turns >= turns
                ):
                    return
                await anyio.sleep(0.02)

    holder: dict[str, Any] = {}
    with capture_logs() as logs:
        async with anyio.create_task_group() as tg:
            sched = ThreadScheduler(
                task_group=tg, run_job=run_job, inject_job=inject_live_followup
            )

            async def follow_ups() -> None:
                await _wait_idle(1)
                await sched.enqueue(_job("/compact", 20))
                await _wait_idle(2)
                await sched.enqueue(_job("after", 30))

            async def drive() -> None:
                holder["transport"] = await _drive("compact_followup")

            tg.start_soon(follow_ups)
            tg.start_soon(drive)

    transport = holder["transport"]
    events = [r.get("event") for r in logs]
    assert "runner.empty_result" not in events
    assert "session.quarantined" not in events
    assert "session.auto_resend_fresh" not in events
    texts = [c["message"].text for c in (*transport.send_calls, *transport.edit_calls)]
    compact_final = [
        t for t in texts if "🗜️ Context compacted · 60k → 2k tokens (manual)" in t
    ]
    assert compact_final
    header = compact_final[-1].splitlines()[0]
    assert header.startswith("done")
    assert "% ctx" not in header  # D5: dropped after the compaction
    first_final = [t for t in texts if "FIRST" in t and t.startswith("done")]
    assert first_final and "30% ctx" in first_final[-1].splitlines()[0]
    after_final = [t for t in texts if "ECHO: after" in t]
    assert after_final and "10% ctx" in after_final[-1].splitlines()[0]
    completed = [r for r in logs if r.get("event") == "runner.completed"]
    assert any(r.get("compactions") == 1 for r in completed)


@pytest.mark.usefixtures("_fake_window")
async def test_819_context_pct_in_progress_and_final_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _watchdog(monkeypatch)
    transport = await _drive("context_usage_growth", wake_s=0.7)
    texts = [c["message"].text for c in (*transport.send_calls, *transport.edit_calls)]
    final = [t for t in texts if "GROWN" in t]
    assert final and final[-1].splitlines()[0].endswith("· 62% ctx")
    progress_headers = [
        t.splitlines()[0] for t in texts if "GROWN" not in t and "% ctx" in t
    ]
    # The value rises while the turn runs (the header updates on every
    # progress edit), not only at the final.
    assert any("10% ctx" in h or "30% ctx" in h for h in progress_headers), texts


# ── #900: an errored run final is not overtaken by a wake final ──────────────


def _first_index(transport: _OrderedTransport, needle: str) -> int:
    return next(i for i, (_, t, _) in enumerate(transport.log) if needle in t)


def _bridge_watchdog(monkeypatch: pytest.MonkeyPatch, **values: Any) -> None:
    """The bridge's own ``[watchdog]`` read (the #572 retry gate)."""
    import untether.runner_bridge as bridge_mod

    watchdog = WatchdogSettings.model_construct(
        **{**WatchdogSettings().model_dump(), **values}
    )
    monkeypatch.setattr(bridge_mod, "_load_watchdog_settings", lambda: watchdog)


_LIMIT = (
    "You've hit your session limit · resets 5:30pm (Australia/Melbourne) RUN-FAILED"
)


@pytest.mark.parametrize(
    ("wake_ok", "error_text"),
    [(False, None), (True, None), (False, _LIMIT)],
    ids=["wake-error", "wake-ok", "usage-limit"],
)
async def test_900_errored_run_final_lands_before_the_wake_final(
    monkeypatch: pytest.MonkeyPatch, wake_ok: bool, error_text: str | None
) -> None:
    """#900 (mac 2026-10-02): the run's own result is an error (there: the
    usage limit) while a background agent runs on; the agent's wake turn
    finishes before the CLI exits. The run's error final must go out first,
    and exactly once — not be held until the session closes while the wake
    final overtakes it."""
    _watchdog(monkeypatch)
    # The usage-limit text latches a process-wide reset; keep it per test.
    monkeypatch.setattr(claude_mod, "_RATE_LIMIT_RESET_LATCH", {})
    if wake_ok:
        os.environ["FAKE_CLAUDE_WAKE_OK"] = "1"
    if error_text:
        os.environ["FAKE_CLAUDE_ERROR_TEXT"] = error_text
    wake_needle = "WAKE-REPORT" if wake_ok else "WAKE-FAILED"
    with capture_logs() as logs:
        transport = await _drive("error_first_agent_wake", wake_s=0.5)
    run_final = _first_index(transport, "RUN-FAILED")
    wake_final = _first_index(transport, wake_needle)
    assert run_final < wake_final, transport.log
    assert sum("RUN-FAILED" in t for _, t, _ in transport.log) == 1
    assert sum(wake_needle in t for _, t, _ in transport.log) == 1
    assert transport.log[run_final][1].startswith("error")
    early = [r for r in logs if r.get("event") == "final.error_delivered_early"]
    assert len(early) == 1
    # Accounted once: the run's result is not delivered (or costed) again
    # on the post-return path.
    completed = [
        r
        for r in logs
        if r.get("event") == "runner.completed" and "RUN-FAILED" in str(r.get("error"))
    ]
    assert len(completed) == 1


async def test_900_stream_idle_retry_still_sees_the_errored_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An errored result the #572 Type-A retry acts on keeps today's path:
    no early error final — the retry notice, then the resumed run's result
    (here the same stall again, retries exhausted) is the one delivered."""
    _watchdog(monkeypatch)
    _bridge_watchdog(monkeypatch, stream_idle_auto_retry=True)
    # Type A: real output began (num_turns 1, api 400 ms) before the stall.
    os.environ["FAKE_CLAUDE_ERROR_TEXT"] = (
        "API Error: Stream idle timeout - partial response received RUN-FAILED"
    )
    with capture_logs() as logs:
        transport = await _drive("error_first", timeout=40)
    notice = _first_index(transport, "Stream stalled mid-generation")
    run_finals = [i for i, (_, t, _) in enumerate(transport.log) if "RUN-FAILED" in t]
    # Only the resumed (second) run's error is ever rendered.
    assert len(run_finals) == 1 and notice < run_finals[0], transport.log
    events = [r.get("event") for r in logs]
    assert events.count("claude.stream_idle.auto_retry") == 1
    assert events.count("final.error_held_for_recovery") == 1
    # The first run's result was held for the retry; the retry's own run
    # (retries exhausted, nothing left to act) delivers early.
    assert events.count("final.error_delivered_early") == 1


async def test_900_non_live_errored_run_final_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``live_sessions = false``: no live session, so no early error
    delivery — the error final rides the post-return path, once."""
    _watchdog(monkeypatch, live_sessions=False, post_result_idle_timeout=30)
    with capture_logs() as logs:
        transport = await _drive("error_first_agent_wake", wake_s=0.3)
    assert sum("RUN-FAILED" in t for _, t, _ in transport.log) == 1
    assert not any("WAKE-FAILED" in t for _, t, _ in transport.log)
    events = [r.get("event") for r in logs]
    assert "final.error_delivered_early" not in events


# ---------------------------------------------------------------------------
# #991: an early-delivery timeout must not skip what follows the answer
# ---------------------------------------------------------------------------


class _StallAfterAnswerTransport(_OrderedTransport):
    """The run's answer lands, then that call never returns — the #928 shape
    (a Telegram retry stalled behind a message that was already sent)."""

    def __init__(self, needle: str) -> None:
        super().__init__()
        self._needle = needle
        self.stalled = 0

    async def _stall(self, text: str) -> None:
        if self._needle in text:
            self.stalled += 1
            await anyio.sleep_forever()

    async def send(self, *, channel_id, message, options=None):  # type: ignore[override]
        ref = await super().send(
            channel_id=channel_id, message=message, options=options
        )
        await self._stall(message.text)
        return ref

    async def edit(self, *, ref, message, wait=True):  # type: ignore[override]
        edited = await super().edit(ref=ref, message=message, wait=wait)
        await self._stall(message.text)
        return edited


async def _drive_991(
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    transport: _OrderedTransport,
    *,
    wake_s: float,
    send_file: Any = None,
    outbox_config: Any = None,
) -> list[dict[str, Any]]:
    import untether.runner_bridge as bridge_mod

    monkeypatch.setattr(bridge_mod, "_EARLY_DELIVERY_TIMEOUT_S", 0.3)
    os.environ["FAKE_CLAUDE_SCENARIO"] = scenario
    os.environ["FAKE_CLAUDE_WAKE_S"] = str(wake_s)
    cfg = ExecBridgeConfig(
        transport=transport,
        presenter=MarkdownPresenter(),
        final_notify=False,
        send_file=send_file,
        outbox_config=outbox_config,
    )
    runner = _LiveRunner(claude_cmd=str(FAKE_CLI), permission_mode="bypassPermissions")
    with capture_logs() as logs, anyio.fail_after(25.0):
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
            resume_token=None,
        )
    return logs


async def test_991_delivery_timeout_keeps_notices_and_turn_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#991: the answer's send outlives the early-delivery bound. Everything
    queued behind it used to be dropped with it: the turn's outbox files
    waited for the session to close, and the session's closing notice was
    never shown (its listener stayed gated). Both still happen, once each,
    and the answer is not sent again."""
    from untether.settings import TelegramFilesSettings
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    _watchdog(monkeypatch, post_result_bg_max_hold=1.5)
    from untether.telegram import outbox_delivery

    # #1594: pin the run's outbox folder so the test can write into it.
    monkeypatch.setattr(outbox_delivery, "run_outbox_subdir", lambda *_a: "run-t")
    outbox = tmp_path / ".untether-outbox" / "run-t"
    outbox.mkdir(parents=True)
    (outbox / "turn-file.md").write_text("turn file", encoding="utf-8")
    transport = _StallAfterAnswerTransport("waiting")

    async def send_file(channel_id, thread_id, filename, *args: Any, **kw: Any):
        transport.log.append(("file", filename, None))

    token = set_run_base_dir(tmp_path)
    try:
        logs = await _drive_991(
            monkeypatch,
            "bg_bash_wake",
            transport,
            wake_s=30,
            send_file=send_file,
            outbox_config=TelegramFilesSettings(enabled=True),
        )
    finally:
        reset_run_base_dir(token)

    assert any(e["event"] == "final.early_delivery_timeout" for e in logs)
    assert transport.stalled == 1, "the answer was sent again"
    kinds = [(kind, text) for kind, text, _ in transport.log]
    files = [i for i, (kind, _) in enumerate(kinds) if kind == "file"]
    notices = [i for i, (_, text) in enumerate(kinds) if "Closing session" in text]
    assert [kinds[i][1] for i in files] == ["turn-file.md"]
    assert len(notices) == 1
    # Delivered right after the answer, not held until the session closed.
    assert files[0] < notices[0]


async def test_991_delivery_timeout_still_opens_the_status_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#991: the background status message opens after the answer even when
    the answer's send outlives the early-delivery bound — exactly one."""
    _watchdog(monkeypatch)
    _progress(monkeypatch, show_background_tasks=True)
    transport = _StallAfterAnswerTransport("agent started")
    logs = await _drive_991(monkeypatch, "bg_agent_wake", transport, wake_s=1.5)

    assert any(e["event"] == "final.early_delivery_timeout" for e in logs)
    assert transport.stalled == 1, "the answer was sent again"
    kinds = [(kind, text) for kind, text, _ in transport.log]
    status = [
        i
        for i, (kind, text) in enumerate(kinds)
        if kind == "send" and text.startswith("⏳ background (1)")
    ]
    assert len(status) == 1
    report = next(i for i, (_, text) in enumerate(kinds) if "REPORT: all good" in text)
    # Opened while the agent was still running, before its wake turn's report.
    assert status[0] < report


async def test_1591_live_session_owned_before_the_bridge_sees_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review: the runner records the run's chat and topic when it registers
    the live session, so no steer can reach it unowned in the gap before
    the bridge handles the StartedEvent."""
    from untether import live_sessions
    from untether import runner_bridge as bridge_mod
    from untether.utils.paths import (
        reset_run_channel_id,
        reset_run_thread_id,
        set_run_channel_id,
        set_run_thread_id,
    )

    _watchdog(monkeypatch)
    monkeypatch.setattr(bridge_mod, "record_session_owner", lambda *a, **k: None)
    seen: list[Any] = []

    def spy(*args: Any) -> None:
        seen.append((args, args[1] in claude_mod._LIVE_SESSIONS))
        real(*args)

    real = live_sessions.record_session_owner
    monkeypatch.setattr(claude_mod, "record_session_owner", spy)
    chat_token = set_run_channel_id(-100555)
    thread_token = set_run_thread_id(42)
    try:
        await _drive("bg_bash_wake")
    finally:
        reset_run_thread_id(thread_token)
        reset_run_channel_id(chat_token)
    ((args, registered),) = seen
    assert args[2:] == (-100555, 42) and registered is False
    assert live_sessions._SESSION_OWNER[("claude", args[1])][:2] == (-100555, 42)


@pytest.mark.parametrize("command", ["new", "cancel", "cancel, new", "button"])
async def test_1732_new_stops_a_written_followup_that_has_not_started(
    monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """The follow-up is already in Claude's stdin when ``/new`` (#1765: or
    ``/cancel``) lands, so closing stdin alone lets it run. It never starts,
    its card says so, and the session isn't quarantined."""
    from untether.live_followup import inject_live_followup
    from untether.model import ResumeToken
    from untether.scheduler import ThreadJob
    from untether.telegram.commands.topics import _cancel_chat_tasks_counted

    _watchdog(monkeypatch, post_result_limbo_grace=30.0)
    os.environ["FAKE_CLAUDE_SCENARIO"] = "followup"
    os.environ["FAKE_CLAUDE_START_LAG_S"] = "0.8"
    sid = "fake-live-session"
    transport = _OrderedTransport()
    card = await transport.send(channel_id=123, message=RenderedMessage(text="queued"))
    running: dict[MessageRef, RunningTask] = {}
    job = ThreadJob(
        chat_id=123,
        user_msg_id=11,
        text="AFTER",
        resume_token=ResumeToken("claude", sid),
        progress_ref=card,
    )

    async def interfere() -> None:
        while not any("ECHO" in t or "first" in t for t in _texts(transport)[1:]):
            await anyio.sleep(0.02)
            live = claude_mod._LIVE_SESSIONS.get(sid)
            if live is not None and live.idle:
                break
        assert await inject_live_followup(job) is True
        assert claude_mod._LIVE_SESSIONS[sid].state.awaiting_injected
        if "cancel" in command:
            next(iter(running.values())).cancel_requested.set()
        if command == "button":  # #1867: the one on the follow-up's own card
            assert await _tap_cancel(running, card.message_id) == "cancelling..."
        if "new" in command:  # after a /cancel: while the process is stopping
            counts = _cancel_chat_tasks_counted(123, running)
            assert counts.cancelled == (command == "new")

    with capture_logs() as logs, anyio.fail_after(25):
        async with anyio.create_task_group() as tg:
            tg.start_soon(interfere)
            await handle_message(
                ExecBridgeConfig(
                    transport=transport,
                    presenter=MarkdownPresenter(),
                    final_notify=False,
                ),
                runner=_LiveRunner(
                    claude_cmd=str(FAKE_CLI), permission_mode="bypassPermissions"
                ),
                incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
                resume_token=None,
                running_tasks=running,
            )

    ran = any("ECHO: AFTER" in text for _, text, _ in transport.log)
    card_texts = [c["message"].text for c in transport.edit_calls if c["ref"] == card]
    assert sid not in claude_mod._LIVE_SESSIONS
    # The answer already delivered stays delivered.
    assert any(e["event"] == "handle.cancelled_after_delivery" for e in logs)
    assert not ran
    assert len(card_texts) == 1
    if "new" in command:
        assert card_texts[0].startswith("🗑️ Dropped 1 message sent just before /new")
    elif command == "button":
        assert card_texts[0].startswith("`cancelled`")
    else:
        assert "session ended before this message ran" in card_texts[0]
    # #1765: a stop the user asked for keeps the chat's context.
    assert not get_quarantine_store().is_quarantined("claude", sid)
    assert not [e for e in logs if e["event"].endswith("close_grace_expired")]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "command",
    ["new", "cancel", "button", "button, late", "cancel, late", "new, late"],
)
@pytest.mark.parametrize("answer", [1, 2])
async def test_1732_new_stops_the_followup_while_an_answer_is_being_sent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answer: int, command: str
) -> None:
    """The live failure: the previous answer (the run's first or a later one)
    is still going out when ``/new`` (#1765: or ``/cancel``) lands. The
    process must go at once, not after the send, and that answer must still
    arrive. #1867: the same for the cancel button on the follow-up's own card,
    also when Claude has already answered the follow-up by then. #1923: a typed
    ``/cancel`` or ``/new`` doesn't say then that it never ran."""
    import untether.runner_bridge as rb
    from untether.live_followup import inject_live_followup
    from untether.model import ResumeToken
    from untether.scheduler import ThreadJob
    from untether.telegram.commands.topics import _cancel_chat_tasks_counted

    _watchdog(monkeypatch, post_result_limbo_grace=30.0)
    os.environ["FAKE_CLAUDE_SCENARIO"] = "followup"
    late = "late" in command
    os.environ["FAKE_CLAUDE_START_LAG_S"] = "0" if late else "0.8"
    cli_log = tmp_path / "cli.log"
    cli_log.touch()
    os.environ["FAKE_CLAUDE_STDIN_LOG"] = str(cli_log)
    sid = "fake-live-session"
    transport = _OrderedTransport()
    card = await transport.send(channel_id=123, message=RenderedMessage(text="queued"))
    running: dict[MessageRef, RunningTask] = {}
    sending, sent = anyio.Event(), anyio.Event()
    calls = 0

    async def footer(_runner: Any, message: Any, *_a: Any, **_k: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == answer:
            sending.set()
            with anyio.move_on_after(5):
                await sent.wait()
        return message

    monkeypatch.setattr(rb, "_append_subscription_footer", footer)

    async def write(text: str, ref: MessageRef | None = None) -> None:
        while (live := claude_mod._LIVE_SESSIONS.get(sid)) is None or not live.idle:
            await anyio.sleep(0.02)
        job = ThreadJob(
            chat_id=123,
            user_msg_id=11,
            text=text,
            resume_token=ResumeToken("claude", sid),
            progress_ref=ref,
        )
        assert await inject_live_followup(job) is True

    async def interfere() -> None:
        if answer == 2:
            await write("ONE")
        await sending.wait()
        await write("TWO", card)
        pid = claude_mod._LIVE_SESSIONS[sid].pid
        assert pid is not None
        while late and cli_log.read_text().count(" answered") < answer:
            await anyio.sleep(0.02)  # Claude has answered TWO as well
        if "new" in command:
            _cancel_chat_tasks_counted(123, running)
        elif "button" in command:
            for _ in range(2):
                assert await _tap_cancel(running, card.message_id) == "cancelling..."
        else:
            next(iter(running.values())).cancel_requested.set()
        with anyio.fail_after(0.7):  # before TWO's turn would have started
            with contextlib.suppress(ProcessLookupError):
                while True:
                    os.kill(pid, 0)
                    await anyio.sleep(0.02)
        sent.set()

    with capture_logs() as logs, anyio.fail_after(25):
        async with anyio.create_task_group() as tg:
            tg.start_soon(interfere)
            await handle_message(
                ExecBridgeConfig(
                    transport=transport,
                    presenter=MarkdownPresenter(),
                    final_notify=False,
                ),
                runner=_LiveRunner(
                    claude_cmd=str(FAKE_CLI), permission_mode="bypassPermissions"
                ),
                incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
                resume_token=None,
                running_tasks=running,
            )

    texts = [text for _, text, _ in transport.log]
    assert any(("ECHO: ONE" if answer == 2 else "FIRST") in t for t in texts), texts
    assert not any("ECHO: TWO" in t for t in texts)
    assert sum("cancelled" in t for t in texts) == ("button" in command or late)
    dropped = [c for c in transport.edit_calls if c["ref"] == card]
    assert {
        "new": "just before /new",
        "cancel": "ended before this message ran",
    }.get(command, "`cancelled`") in dropped[-1]["message"].text
    assert not get_quarantine_store().is_quarantined("claude", sid)
    # Untether's own stop is not reported as a crash.
    assert not [e for e in logs if e["event"].endswith("died_unexpectedly")]
    names = [e["event"] for e in logs]  # #1744
    assert names.count("subprocess.exit") == names.count("subprocess.spawn") == 1


@pytest.mark.parametrize("written", ["before the drain", "while it is closing"])
async def test_1765_restart_drain_lets_a_written_followup_finish(
    monkeypatch: pytest.MonkeyPatch, written: str
) -> None:
    """The restart drain closed a session whose follow-up was written but not
    started: it started anyway, the close grace cut it off, and the session was
    quarantined. The drain waits for it, as for any other turn."""
    from untether.live_followup import inject_live_followup
    from untether.model import ResumeToken
    from untether.runner_bridge import close_idle_live_sessions
    from untether.scheduler import ThreadJob

    _watchdog(monkeypatch, post_result_limbo_grace=30.0)
    os.environ["FAKE_CLAUDE_START_LAG_S"] = "0.8"
    sid = "fake-live-session"
    running: dict[MessageRef, RunningTask] = {}
    job = ThreadJob(
        chat_id=123,
        user_msg_id=11,
        text="AFTER",
        resume_token=ResumeToken("claude", sid),
        progress_ref=None,
    )

    def labels(session_id: str, *_: Any) -> list[str]:
        # The close looks for Codex plugin jobs in a thread before its lock.
        if written == "while it is closing":
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not (
                claude_mod._LIVE_SESSIONS[session_id].state.awaiting_injected
            ):
                time.sleep(0.01)
        return []

    monkeypatch.setattr(claude_mod, "session_plugin_job_labels", labels)

    async def drain() -> None:
        while (live := claude_mod._LIVE_SESSIONS.get(sid)) is None or not live.idle:
            await anyio.sleep(0.02)
        if written == "before the drain":
            assert await inject_live_followup(job) is True
            await close_idle_live_sessions(running, "drain")
        else:
            async with anyio.create_task_group() as closing:
                closing.start_soon(close_idle_live_sessions, running, "drain")
                assert await inject_live_followup(job) is True
        while sid in claude_mod._LIVE_SESSIONS:
            await anyio.sleep(0.1)
            await close_idle_live_sessions(running, "drain")

    with capture_logs() as logs:
        async with anyio.create_task_group() as tg:
            tg.start_soon(drain)
            transport = await _drive(
                "followup", running_tasks=running, timings=_FAST_CLOSE
            )

    assert any("ECHO: AFTER" in text for _, text, _ in transport.log)
    assert not get_quarantine_store().is_quarantined("claude", sid)
    assert not [e for e in logs if e["event"].endswith("close_grace_expired")]


async def test_1732_new_stops_a_turn_that_opens_while_cancel_is_closing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``/cancel`` closes an idle session over a background agent, which
    ignores stdin EOF and may still run its wake turn. ``/new`` stops that
    turn at once instead of leaving it the close grace."""
    from untether.telegram.commands.topics import _cancel_chat_tasks_counted

    _watchdog(monkeypatch)
    os.environ["FAKE_CLAUDE_EOF_MODE"] = "until_sigint"
    running: dict[MessageRef, RunningTask] = {}
    took: list[float] = []

    async def interfere() -> None:
        while (
            live := claude_mod._LIVE_SESSIONS.get("fake-live-session")
        ) is None or not live.idle:
            await anyio.sleep(0.02)
        (task,) = {id(t): t for t in running.values()}.values()
        task.cancel_requested.set()
        while not live.closing:
            await anyio.sleep(0.02)
        live.state.turn_open = True  # the agent's wake turn
        assert _cancel_chat_tasks_counted(123, running).cancelled == 0
        started = anyio.current_time()
        while "fake-live-session" in claude_mod._LIVE_SESSIONS:
            await anyio.sleep(0.02)
        took.append(anyio.current_time() - started)

    async with anyio.create_task_group() as tg:
        tg.start_soon(interfere)
        await _drive(
            "bg_agent_silent",
            running_tasks=running,
            timings={"_live_close_grace_s": 15.0},
        )
    assert took[0] < 7  # the grace alone is 15 s


async def test_1867_the_cards_cancel_button_works_once_claude_has_opened_the_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_live_session_bridge import AheadOfTheBridge, tap_in_the_gap
    from untether.model import ResumeToken

    _watchdog(monkeypatch, post_result_limbo_grace=30.0)
    os.environ["FAKE_CLAUDE_SCENARIO"] = "followup"
    os.environ["FAKE_CLAUDE_FOLLOWUP_WORK_S"] = "5"
    runner = _LiveRunner(claude_cmd=str(FAKE_CLI), permission_mode="bypassPermissions")
    await tap_in_the_gap(
        AheadOfTheBridge(runner),
        ResumeToken("claude", "fake-live-session"),
        "FIRST",
        reported="claude.turn.started",
    )


async def test_1867_a_second_tap_leaves_the_running_turn_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_live_session_bridge import double_tap_while_running
    from untether.model import ResumeToken

    _watchdog(monkeypatch, post_result_limbo_grace=30.0)
    os.environ["FAKE_CLAUDE_SCENARIO"] = "followup"
    os.environ["FAKE_CLAUDE_RESULT_DELAY_S"] = "1.5"
    runner = _LiveRunner(claude_cmd=str(FAKE_CLI), permission_mode="bypassPermissions")
    token = ResumeToken("claude", "fake-live-session")
    await double_tap_while_running(runner, token, "FIRST")
