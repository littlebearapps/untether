"""Tests for the loop_scheduler module (#289).

Covers registration, persistence, cancellation, the fire path, the
do-not-resume sentinel, and restart resilience.  Mirrors the shape of
``test_at_command.py``: ``FakeTransport`` + ``RunJobRecorder`` + an
optional ``runtime`` stand-in for tests that exercise the chat→engine
freeze.
"""

from __future__ import annotations

import datetime
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
import pytest

from untether import loop_scheduler
from untether.context import RunContext
from untether.transport import MessageRef

pytestmark = pytest.mark.anyio


# ── Fakes ────────────────────────────────────────────────────────────────


@dataclass
class FakeTransport:
    sent: list[Any] = None  # type: ignore[assignment]

    def __post_init__(self):
        self.sent = []

    async def send(self, *, channel_id, message, options=None, **_):
        self.sent.append((channel_id, message.text, options))
        return MessageRef(channel_id=channel_id, message_id=9999)

    async def edit(self, *, ref, message, **_):
        return ref

    async def delete(self, ref):
        return None


class RunJobRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def __call__(self, *args, **kwargs):
        self.calls.append(args)


async def _noop_run_job(*args, **kwargs):
    return None


# ── Helpers ──────────────────────────────────────────────────────────────


def _register_simple_cron(
    chat_id: int = 100,
    *,
    session_id: str = "sess-abc",
    tool_use_id: str | None = None,
    prompt: str = "check deploy",
    cron_expression: str = "*/5 * * * *",
    recurring: bool = True,
) -> str:
    if tool_use_id is None:
        tool_use_id = f"tu-{chat_id}-{prompt[:8]}"
    return loop_scheduler.register_pending_cron(
        session_id=session_id,
        tool_use_id=tool_use_id,
        cron_expression=cron_expression,
        prompt=prompt,
        recurring=recurring,
        chat_id=chat_id,
    )


# ── Install / uninstall lifecycle ───────────────────────────────────────


class TestInstallUninstall:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    async def test_register_when_not_installed_raises(self):
        with pytest.raises(loop_scheduler.LoopSchedulerError):
            loop_scheduler.register_pending_cron(
                session_id="sess",
                tool_use_id="tu1",
                cron_expression="* * * * *",
                prompt="x",
                recurring=True,
                chat_id=1,
            )

    async def test_install_then_uninstall_clears_state(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                _register_simple_cron(chat_id=42)
                assert loop_scheduler.active_count() == 1
            finally:
                tg.cancel_scope.cancel()
        loop_scheduler.uninstall()
        assert loop_scheduler.active_count() == 0

    async def test_uninstall_clears_do_not_resume(self):
        loop_scheduler.mark_do_not_resume("sess-xyz")
        assert loop_scheduler.is_do_not_resume("sess-xyz")
        loop_scheduler.uninstall()
        assert not loop_scheduler.is_do_not_resume("sess-xyz")


# ── Registration ────────────────────────────────────────────────────────


class TestRegisterCron:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    async def test_register_recurring_cron(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                token = _register_simple_cron(chat_id=7, prompt="ping")
                assert token.startswith("ut_loop_")
                pending = loop_scheduler.pending_for_chat(7)
                assert len(pending) == 1
                assert pending[0].kind == "cron"
                assert pending[0].cron_expression == "*/5 * * * *"
                assert pending[0].prompt == "ping"
                assert pending[0].recurring is True
                assert pending[0].fire_at_monotonic > 0
            finally:
                tg.cancel_scope.cancel()

    async def test_register_one_shot_cron(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                token = _register_simple_cron(
                    chat_id=8, recurring=False, prompt="reminder"
                )
                pending = loop_scheduler.pending_for_chat(8)
                assert len(pending) == 1
                assert pending[0].recurring is False
                assert pending[0].token == token
            finally:
                tg.cancel_scope.cancel()

    async def test_register_invalid_cron_raises(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                with pytest.raises(loop_scheduler.LoopSchedulerError):
                    loop_scheduler.register_pending_cron(
                        session_id="s",
                        tool_use_id="t",
                        cron_expression="not-a-cron",
                        prompt="p",
                        recurring=True,
                        chat_id=9,
                    )
            finally:
                tg.cancel_scope.cancel()

    async def test_register_stamps_trigger_source_loop(self):
        """Trigger source ``loop:<token>`` shows in the run footer."""
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                token = _register_simple_cron(chat_id=10)
                entry = loop_scheduler.pending_for_chat(10)[0]
                assert entry.context is not None
                assert entry.context.trigger_source == f"loop:{token}"
            finally:
                tg.cancel_scope.cancel()

    async def test_register_preserves_project_in_context(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                ctx = RunContext(project="acme", branch=None)
                loop_scheduler.register_pending_cron(
                    session_id="s",
                    tool_use_id="t",
                    cron_expression="* * * * *",
                    prompt="p",
                    recurring=True,
                    chat_id=11,
                    context=ctx,
                    engine_override="claude",
                )
                entry = loop_scheduler.pending_for_chat(11)[0]
                assert entry.context.project == "acme"
                assert entry.engine_override == "claude"
            finally:
                tg.cancel_scope.cancel()


class TestRegisterWakeup:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    async def test_register_wakeup(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                token = loop_scheduler.register_pending_wakeup(
                    session_id="s",
                    tool_use_id="t",
                    delay_seconds=600.0,
                    prompt="check",
                    chat_id=20,
                )
                pending = loop_scheduler.pending_for_chat(20)
                assert len(pending) == 1
                assert pending[0].kind == "wakeup"
                assert pending[0].delay_seconds == 600.0
                assert pending[0].recurring is False
                assert pending[0].token == token
            finally:
                tg.cancel_scope.cancel()

    async def test_register_wakeup_zero_delay_raises(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                with pytest.raises(loop_scheduler.LoopSchedulerError):
                    loop_scheduler.register_pending_wakeup(
                        session_id="s",
                        tool_use_id="t",
                        delay_seconds=0,
                        prompt="x",
                        chat_id=21,
                    )
            finally:
                tg.cancel_scope.cancel()

    async def test_register_wakeup_with_fallback(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                loop_scheduler.register_pending_wakeup(
                    session_id="s",
                    tool_use_id="t",
                    delay_seconds=120,
                    prompt="<<autonomous-loop-dynamic>>",
                    fallback_first_user_message="poll the build",
                    chat_id=22,
                )
                entry = loop_scheduler.pending_for_chat(22)[0]
                assert entry.fallback_first_user_message == "poll the build"
            finally:
                tg.cancel_scope.cancel()


# ── Upstream-ID binding ─────────────────────────────────────────────────


class TestBindUpstreamId:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    async def test_bind_then_cancel_by_upstream_id(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                _register_simple_cron(chat_id=30, tool_use_id="tu-bind-1")
                loop_scheduler.bind_upstream_id("tu-bind-1", "abcdef12")
                assert loop_scheduler.cancel_by_upstream_id("abcdef12") is True
                assert loop_scheduler.active_count() == 0
            finally:
                tg.cancel_scope.cancel()

    async def test_bind_unknown_tool_use_id_is_noop(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                # Should not raise.
                loop_scheduler.bind_upstream_id("nonexistent", "deadbeef")
            finally:
                tg.cancel_scope.cancel()

    async def test_cancel_by_unknown_upstream_id_returns_false(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                assert loop_scheduler.cancel_by_upstream_id("nope") is False
            finally:
                tg.cancel_scope.cancel()


# ── Cancellation ────────────────────────────────────────────────────────


class TestCancellation:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    async def test_cancel_by_token_marks_do_not_resume(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                token = _register_simple_cron(chat_id=40, session_id="sess-40")
                assert loop_scheduler.cancel_by_token(token) is True
                assert loop_scheduler.is_do_not_resume("sess-40") is True
                assert loop_scheduler.active_count() == 0
            finally:
                tg.cancel_scope.cancel()

    async def test_cancel_by_unknown_token_returns_false(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                assert loop_scheduler.cancel_by_token("nope") is False
            finally:
                tg.cancel_scope.cancel()

    async def test_cancel_pending_for_chat_only_drops_chat(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                _register_simple_cron(chat_id=50, prompt="a", tool_use_id="tu-50a")
                _register_simple_cron(chat_id=50, prompt="b", tool_use_id="tu-50b")
                _register_simple_cron(chat_id=51, prompt="c", tool_use_id="tu-51c")
                cancelled = loop_scheduler.cancel_pending_for_chat(50)
                assert cancelled == 2
                assert loop_scheduler.active_count() == 1
                assert loop_scheduler.pending_for_chat(51)[0].prompt == "c"
            finally:
                tg.cancel_scope.cancel()

    async def test_826_cancel_pending_for_chat_thread_filter(self):
        """#826: a thread filter drops only the matching topic's loops."""
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                for thread_id, tu in ((6, "tu-6"), (10, "tu-10"), (None, "tu-g")):
                    loop_scheduler.register_pending_cron(
                        session_id=f"sess-{tu}",
                        tool_use_id=tu,
                        cron_expression="*/5 * * * *",
                        prompt=tu,
                        recurring=True,
                        chat_id=52,
                        thread_id=thread_id,
                    )
                cancelled = loop_scheduler.cancel_pending_for_chat(
                    52, thread_filter=lambda t: t == 6
                )
                assert cancelled == 1
                remaining = {e.thread_id for e in loop_scheduler.pending_for_chat(52)}
                assert remaining == {10, None}
                # Default (no filter) still drops the whole chat.
                assert loop_scheduler.cancel_pending_for_chat(52) == 2
                assert loop_scheduler.pending_for_chat(52) == []
            finally:
                tg.cancel_scope.cancel()


# ── Inspection ──────────────────────────────────────────────────────────


class TestInspection:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    async def test_active_count_excludes_cancelled(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                t1 = _register_simple_cron(chat_id=60, prompt="a", tool_use_id="t60a")
                _register_simple_cron(chat_id=60, prompt="b", tool_use_id="t60b")
                assert loop_scheduler.active_count() == 2
                loop_scheduler.cancel_by_token(t1)
                assert loop_scheduler.active_count() == 1
            finally:
                tg.cancel_scope.cancel()

    async def test_next_fire_for_session_returns_min(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                loop_scheduler.register_pending_wakeup(
                    session_id="sess-shared",
                    tool_use_id="t1",
                    delay_seconds=600,
                    prompt="x",
                    chat_id=70,
                )
                loop_scheduler.register_pending_wakeup(
                    session_id="sess-shared",
                    tool_use_id="t2",
                    delay_seconds=120,
                    prompt="y",
                    chat_id=70,
                )
                next_fire = loop_scheduler.next_fire_for_session("sess-shared")
                assert next_fire is not None
            finally:
                tg.cancel_scope.cancel()

    async def test_next_fire_for_unknown_session_is_none(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                assert loop_scheduler.next_fire_for_session("nope") is None
            finally:
                tg.cancel_scope.cancel()


# ── Cron next-fire computation ──────────────────────────────────────────


class TestNextCronFire:
    def test_simple_every_minute(self):
        result = loop_scheduler._next_cron_fire("* * * * *")
        assert result is not None
        assert result > 0

    def test_malformed_returns_none(self):
        assert loop_scheduler._next_cron_fire("not-a-cron") is None
        assert loop_scheduler._next_cron_fire("") is None
        assert loop_scheduler._next_cron_fire("* * *") is None

    def test_out_of_range_rejected_without_scanning(self, monkeypatch):
        """#1144: a well-shaped but invalid expression is rejected by the
        shared grammar up front, not by walking a year of minutes."""

        def _no_scan(*_a, **_k):
            raise AssertionError("cron_matches should not be called")

        monkeypatch.setattr(loop_scheduler, "cron_matches", _no_scan)
        assert loop_scheduler._next_cron_fire("99 99 * * *") is None
        assert loop_scheduler._next_cron_fire("a b c d e") is None
        assert loop_scheduler._next_cron_fire("*/0 * * * *") is None

    def test_every_5_minutes(self):
        result = loop_scheduler._next_cron_fire("*/5 * * * *")
        assert result is not None

    def test_1598_impossible_date_is_rejected_quickly(self):
        """31 February walked a year of minutes (~1 s) on the event loop."""
        start = time.perf_counter()
        assert loop_scheduler._next_cron_fire("0 0 31 2 *") is None
        assert loop_scheduler._next_cron_fire("0 0 30 2 *") is None
        assert time.perf_counter() - start < 0.05

    @pytest.mark.parametrize(
        "expression",
        ["* * * * *", "*/5 * * * *", "30 14 * * *", "0 */6 * * *", "15 9 * * 1-5"],
    )
    def test_1598_matches_a_minute_by_minute_walk(self, expression):
        from untether.triggers.cron import cron_matches

        now_wall = datetime.datetime.now()
        now_mono = time.monotonic()
        result = loop_scheduler._next_cron_fire(expression)
        assert result is not None
        got = now_wall + datetime.timedelta(seconds=result - now_mono)
        expected = now_wall.replace(second=0, microsecond=0)
        for _ in range(8 * 24 * 60):
            expected += datetime.timedelta(minutes=1)
            if cron_matches(expression, expected):
                break
        assert abs((got - expected).total_seconds()) < 2


# ── Fire path ───────────────────────────────────────────────────────────


class TestFirePath:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    async def test_fire_skips_cancelled_entry(self):
        recorder = RunJobRecorder()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = _register_simple_cron(chat_id=80)
                loop_scheduler.cancel_by_token(token)
                # Should be a no-op even though the token still has an entry
                # in the cancelled state.
                await loop_scheduler._fire(token)
                assert recorder.calls == []
            finally:
                tg.cancel_scope.cancel()

    async def test_826_fire_notice_and_run_go_to_entry_thread(self):
        """#826: a topic's loop fire posts its notice in that topic and runs
        there (the run replies to the notice)."""
        recorder = RunJobRecorder()
        transport = FakeTransport()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, transport, 1)
            try:
                token = loop_scheduler.register_pending_cron(
                    session_id="sess-t6",
                    tool_use_id="tu-t6",
                    cron_expression="*/5 * * * *",
                    prompt="p",
                    recurring=True,
                    chat_id=86,
                    thread_id=6,
                )
                entry = loop_scheduler._PENDING_BY_TOKEN[token]
                await loop_scheduler._spawn_loop_iteration(entry)
                assert transport.sent[0][2].thread_id == 6
                assert recorder.calls[0][5] == 6
            finally:
                tg.cancel_scope.cancel()

    async def test_fire_skips_unknown_token(self):
        recorder = RunJobRecorder()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                await loop_scheduler._fire("ut_loop_deadbeef")
                assert recorder.calls == []
            finally:
                tg.cancel_scope.cancel()

    async def test_fire_skips_when_max_iterations_reached(self):
        recorder = RunJobRecorder()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = loop_scheduler.register_pending_cron(
                    session_id="s",
                    tool_use_id="t",
                    cron_expression="* * * * *",
                    prompt="p",
                    recurring=True,
                    chat_id=81,
                    max_iterations=1,
                )
                entry = loop_scheduler._PENDING_BY_TOKEN[token]
                entry.iteration_count = 1  # already at cap
                await loop_scheduler._fire(token)
                assert recorder.calls == []
                assert entry.cancelled is True
            finally:
                tg.cancel_scope.cancel()

    async def test_fire_skips_when_do_not_resume_set(self):
        recorder = RunJobRecorder()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = _register_simple_cron(chat_id=82, session_id="sess-blocked")
                loop_scheduler.mark_do_not_resume("sess-blocked")
                await loop_scheduler._fire(token)
                assert recorder.calls == []
                # Entry should be expired (not just skipped).
                assert token not in loop_scheduler._PENDING_BY_TOKEN
            finally:
                tg.cancel_scope.cancel()

    async def test_fire_drops_when_chat_busy(self):
        recorder = RunJobRecorder()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(
                tg,
                recorder,
                FakeTransport(),
                1,
                is_chat_busy=lambda _chat_id: True,
            )
            try:
                token = _register_simple_cron(chat_id=83)
                await loop_scheduler._fire(token)
                # No run dispatched.
                assert recorder.calls == []
                # Entry preserved (rearm scheduled in task group, not awaited here).
                assert token in loop_scheduler._PENDING_BY_TOKEN
            finally:
                tg.cancel_scope.cancel()

    async def test_fire_defers_while_session_alive_not_closeable(self, monkeypatch):
        """#925: an alive session that can't be closed (not live-idle) defers
        the fire; a cancel ends the retry without a run."""
        recorder = RunJobRecorder()
        from untether.runners import claude as claude_mod

        monkeypatch.setattr(
            claude_mod,
            "is_session_alive",
            lambda sid: sid == "sess-alive",
        )
        monkeypatch.setattr(loop_scheduler, "_redundancy_check_interval", lambda: 0.01)
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = _register_simple_cron(chat_id=84, session_id="sess-alive")
                tg.start_soon(loop_scheduler._fire, token)
                await anyio.sleep(0.05)
                assert recorder.calls == []
                assert token in loop_scheduler._PENDING_BY_TOKEN
                loop_scheduler.cancel_by_token(token)
                await anyio.sleep(0.03)
                assert recorder.calls == []
            finally:
                tg.cancel_scope.cancel()

    async def test_fire_dispatches_run_with_wrapped_prompt(self, monkeypatch):
        recorder = RunJobRecorder()
        from untether.runners import claude as claude_mod

        monkeypatch.setattr(claude_mod, "is_session_alive", lambda _sid: False)
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = loop_scheduler.register_pending_wakeup(
                    session_id="sess-fire",
                    tool_use_id="t",
                    delay_seconds=120,
                    prompt="check the deploy",
                    chat_id=85,
                )
                await loop_scheduler._fire(token)
                assert len(recorder.calls) == 1
                args = recorder.calls[0]
                # Layout per at_scheduler._run_delayed (run_job 11-arg):
                # (chat_id, message_id, prompt, resume_token, context,
                #  thread_id, chat_session_key, reply_ref, on_thread_known,
                #  engine_override, progress_ref)
                assert args[0] == 85
                assert "Loop iteration 1" in args[2]
                assert "check the deploy" in args[2]
                assert args[3] is not None
                assert args[3].engine == "claude"
                assert args[3].value == "sess-fire"
            finally:
                tg.cancel_scope.cancel()

    async def test_fire_uses_fallback_for_sentinel_prompt(self, monkeypatch):
        recorder = RunJobRecorder()
        from untether.runners import claude as claude_mod

        monkeypatch.setattr(claude_mod, "is_session_alive", lambda _sid: False)
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = loop_scheduler.register_pending_wakeup(
                    session_id="s",
                    tool_use_id="t",
                    delay_seconds=120,
                    prompt="<<autonomous-loop-dynamic>>",
                    fallback_first_user_message="poll the build",
                    chat_id=86,
                )
                await loop_scheduler._fire(token)
                assert len(recorder.calls) == 1
                wrapped = recorder.calls[0][2]
                assert "poll the build" in wrapped
                assert "<<autonomous-loop-dynamic>>" not in wrapped
            finally:
                tg.cancel_scope.cancel()

    async def test_fire_one_shot_wakeup_expires_after_fire(self, monkeypatch):
        recorder = RunJobRecorder()
        from untether.runners import claude as claude_mod

        monkeypatch.setattr(claude_mod, "is_session_alive", lambda _sid: False)
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = loop_scheduler.register_pending_wakeup(
                    session_id="s",
                    tool_use_id="t",
                    delay_seconds=120,
                    prompt="x",
                    chat_id=87,
                )
                await loop_scheduler._fire(token)
                # One-shot — expired after firing.
                assert token not in loop_scheduler._PENDING_BY_TOKEN
            finally:
                tg.cancel_scope.cancel()


# ── Persistence ─────────────────────────────────────────────────────────


class TestPersistence:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    async def test_register_writes_state_file(self, tmp_path: Path):
        state_path = tmp_path / "active_loops.json"
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(
                tg, _noop_run_job, FakeTransport(), 1, state_path=state_path
            )
            try:
                _register_simple_cron(chat_id=200)
                assert state_path.exists()
                assert b'"entries"' in state_path.read_bytes()
            finally:
                tg.cancel_scope.cancel()

    async def test_restart_restores_pending_entries(self, tmp_path: Path):
        state_path = tmp_path / "active_loops.json"
        # First install: register one entry, persist.
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(
                tg, _noop_run_job, FakeTransport(), 1, state_path=state_path
            )
            try:
                token = loop_scheduler.register_pending_wakeup(
                    session_id="sess-persisted",
                    tool_use_id="t",
                    delay_seconds=3600,
                    prompt="long delay",
                    chat_id=201,
                )
            finally:
                tg.cancel_scope.cancel()
        loop_scheduler.uninstall()

        # Second install — must restore the entry from disk.
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(
                tg, _noop_run_job, FakeTransport(), 1, state_path=state_path
            )
            try:
                pending = loop_scheduler.pending_for_chat(201)
                assert len(pending) == 1
                assert pending[0].token == token
                assert pending[0].prompt == "long delay"
                assert pending[0].resume_token == "sess-persisted"
            finally:
                tg.cancel_scope.cancel()

    async def test_restart_skips_cancelled_entries(self, tmp_path: Path):
        state_path = tmp_path / "active_loops.json"
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(
                tg, _noop_run_job, FakeTransport(), 1, state_path=state_path
            )
            try:
                token = _register_simple_cron(chat_id=202)
                loop_scheduler.cancel_by_token(token)
            finally:
                tg.cancel_scope.cancel()
        loop_scheduler.uninstall()

        # Restart — cancelled entry should not be restored.
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(
                tg, _noop_run_job, FakeTransport(), 1, state_path=state_path
            )
            try:
                assert loop_scheduler.active_count() == 0
            finally:
                tg.cancel_scope.cancel()

    async def test_do_not_resume_persists_across_restart(self, tmp_path: Path):
        state_path = tmp_path / "active_loops.json"
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(
                tg, _noop_run_job, FakeTransport(), 1, state_path=state_path
            )
            try:
                loop_scheduler.mark_do_not_resume("sess-blocked")
            finally:
                tg.cancel_scope.cancel()
        loop_scheduler.uninstall()

        async with anyio.create_task_group() as tg:
            loop_scheduler.install(
                tg, _noop_run_job, FakeTransport(), 1, state_path=state_path
            )
            try:
                assert loop_scheduler.is_do_not_resume("sess-blocked")
            finally:
                tg.cancel_scope.cancel()

    async def test_corrupt_state_file_is_ignored(self, tmp_path: Path):
        state_path = tmp_path / "active_loops.json"
        state_path.write_text("not valid json{{")
        async with anyio.create_task_group() as tg:
            # Should not raise.
            loop_scheduler.install(
                tg, _noop_run_job, FakeTransport(), 1, state_path=state_path
            )
            try:
                assert loop_scheduler.active_count() == 0
            finally:
                tg.cancel_scope.cancel()

    async def test_persistence_disabled_when_no_path(self):
        """install(state_path=None) skips persistence — used by tests."""
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                _register_simple_cron(chat_id=203)
                # No file created anywhere; nothing to assert directly,
                # but the call must not have raised on persist.
                assert loop_scheduler.active_count() == 1
            finally:
                tg.cancel_scope.cancel()


# ── do-not-resume sentinel ──────────────────────────────────────────────


class TestDoNotResume:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    def test_mark_then_check(self):
        loop_scheduler.mark_do_not_resume("sess-x")
        assert loop_scheduler.is_do_not_resume("sess-x")

    def test_unknown_session_returns_false(self):
        assert not loop_scheduler.is_do_not_resume("never-marked")

    def test_mark_is_idempotent(self):
        loop_scheduler.mark_do_not_resume("sess-y")
        loop_scheduler.mark_do_not_resume("sess-y")
        assert loop_scheduler.is_do_not_resume("sess-y")


# ── #925: Untether owns the schedule (rc20) ─────────────────────────────


def _patch_live(
    monkeypatch,
    *,
    alive=lambda sid: True,
    accepting=lambda sid: False,
    closeable=lambda sid: False,
    close_result=True,
    closes: list | None = None,
    interval: float = 0.01,
):
    """Stub the live-session probes the fire path consults."""
    monkeypatch.setattr(loop_scheduler, "_is_session_alive_safe", alive)
    monkeypatch.setattr(loop_scheduler, "_is_session_accepting_safe", accepting)
    monkeypatch.setattr(loop_scheduler, "_live_session_loop_closeable_safe", closeable)

    async def _close(sid):
        if closes is not None:
            closes.append(sid)
        return close_result(sid) if callable(close_result) else close_result

    monkeypatch.setattr(loop_scheduler, "_close_live_session_for_fire", _close)
    monkeypatch.setattr(loop_scheduler, "_redundancy_check_interval", lambda: interval)


class TestRegisterIdempotent:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    async def test_register_is_idempotent_per_tool_use_id(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                first = _register_simple_cron(chat_id=300, tool_use_id="tu-dup")
                second = _register_simple_cron(chat_id=300, tool_use_id="tu-dup")
                assert first == second
                assert loop_scheduler.active_count() == 1
                assert loop_scheduler.token_for_tool_use("tu-dup") == first
            finally:
                tg.cancel_scope.cancel()

    async def test_cancelled_tool_use_id_is_not_reused(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                first = _register_simple_cron(chat_id=301, tool_use_id="tu-again")
                loop_scheduler.cancel_by_token(first)
                assert loop_scheduler.token_for_tool_use("tu-again") is None
            finally:
                tg.cancel_scope.cancel()

    async def test_entry_summary(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                token = _register_simple_cron(chat_id=302, prompt="tick")
                summary = loop_scheduler.entry_summary(token)
                assert summary is not None
                assert summary["prompt"] == "tick"
                assert summary["cron_expression"] == "*/5 * * * *"
                assert summary["max_iterations"] == 20
                assert loop_scheduler.entry_summary("ut_loop_nope") is None
            finally:
                tg.cancel_scope.cancel()


class TestLiveFirePath:
    """#925 D-D: firing while a process still owns the session."""

    @pytest.fixture(autouse=True)
    def _cleanup(self):
        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    async def test_cron_alive_closeable_closes_session_then_fires(self, monkeypatch):
        from structlog.testing import capture_logs

        recorder = RunJobRecorder()
        closes: list[str] = []
        _patch_live(monkeypatch, closeable=lambda sid: True, closes=closes)
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = _register_simple_cron(chat_id=310, session_id="sess-live")
                entry = loop_scheduler._PENDING_BY_TOKEN[token]
                with capture_logs() as logs:
                    await loop_scheduler._fire(token)
                assert closes == ["sess-live"]
                assert len(recorder.calls) == 1
                assert entry.iteration_count == 1
                assert any(
                    e["event"] == "loop.live_session_closed_for_fire" for e in logs
                )
            finally:
                tg.cancel_scope.cancel()

    async def test_cron_alive_busy_defers_then_skips_at_next_fire(self, monkeypatch):
        from structlog.testing import capture_logs

        recorder = RunJobRecorder()
        _patch_live(monkeypatch)
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = _register_simple_cron(chat_id=311, session_id="sess-busy")
                entry = loop_scheduler._PENDING_BY_TOKEN[token]
                generation = entry.generation
                # The next cron fire lands 50 ms from now.
                monkeypatch.setattr(
                    loop_scheduler,
                    "_next_cron_fire",
                    lambda _expr: time.monotonic() + 0.05,
                )
                with capture_logs() as logs:
                    await loop_scheduler._fire(token)
                assert recorder.calls == []
                assert entry.iteration_count == 0
                assert entry.generation == generation + 1  # re-armed
                assert token in loop_scheduler._PENDING_BY_TOKEN
                events = [e["event"] for e in logs]
                assert "loop.iteration_skipped_session_busy" in events
                assert "loop.fire_deferred_session_busy" in events
                assert "loop.fire_skipped_subprocess_alive" not in events
            finally:
                tg.cancel_scope.cancel()

    async def test_cron_alive_busy_then_idle_fires_once(self, monkeypatch):
        recorder = RunJobRecorder()
        probes: list[str] = []

        def closeable(sid):
            probes.append(sid)
            return len(probes) >= 2  # busy on the first probe, idle after

        _patch_live(monkeypatch, closeable=closeable)
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = _register_simple_cron(chat_id=312, session_id="s")
                entry = loop_scheduler._PENDING_BY_TOKEN[token]
                await loop_scheduler._fire(token)
                assert len(recorder.calls) == 1
                assert entry.iteration_count == 1
            finally:
                tg.cancel_scope.cancel()

    async def test_cron_close_refused_falls_back_to_busy_retry(self, monkeypatch):
        """§13 amendment 2: a refused close (a follow-up got in first) is
        busy — never spawn the iteration then."""
        recorder = RunJobRecorder()
        closes: list[str] = []
        _patch_live(
            monkeypatch,
            closeable=lambda sid: True,
            close_result=False,
            closes=closes,
        )
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = _register_simple_cron(chat_id=313, session_id="s")
                monkeypatch.setattr(
                    loop_scheduler,
                    "_next_cron_fire",
                    lambda _expr: time.monotonic() + 0.05,
                )
                await loop_scheduler._fire(token)
                assert recorder.calls == []
                assert len(closes) >= 1
            finally:
                tg.cancel_scope.cancel()

    @pytest.mark.parametrize("recurring", [True, False])
    @pytest.mark.parametrize(
        "case", ["cli_timer", "suppressed", "not_accepting", "gone"]
    )
    async def test_1773_open_session_whose_cli_took_the_job_is_left_alone(
        self, monkeypatch, case: str, recurring: bool
    ):
        """``own_schedule = false``: Claude Code accepted the job, so its own
        timer runs it while the session is open. Closing the session to run it
        here too gave two answers. Untether still steps in when that timer
        can't fire: switched off in the session, or the session has gone."""
        from structlog.testing import capture_logs

        monkeypatch.setattr(loop_scheduler, "own_schedule_enabled", lambda: False)
        probes: list[str] = []

        def alive(sid: str) -> bool:
            probes.append(sid)
            return case != "gone" and not (case == "not_accepting" and len(probes) > 2)

        closes: list[str] = []
        _patch_live(
            monkeypatch,
            alive=alive,
            accepting=lambda sid: case != "not_accepting",
            closeable=lambda sid: case != "not_accepting",
            closes=closes,
        )
        recorder = RunJobRecorder()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = loop_scheduler.register_pending_cron(
                    session_id="s-native",
                    tool_use_id="tu-native",
                    cron_expression="*/5 * * * *",
                    recurring=recurring,
                    prompt="tick",
                    chat_id=316,
                )
                loop_scheduler.bind_upstream_id("tu-native", "abcd1234")
                entry = loop_scheduler._PENDING_BY_TOKEN[token]
                generation = entry.generation
                if case == "suppressed":
                    loop_scheduler.mark_cron_suppressed(
                        "s-native", "legacy", until=time.time() + 60, source="test"
                    )
                with capture_logs() as logs:
                    if case == "cli_timer" and not recurring:
                        entry.fire_at_wallclock = time.time()
                        tg.start_soon(loop_scheduler._fire, token)
                        await anyio.sleep(0.05)
                        assert token in loop_scheduler._PENDING_BY_TOKEN
                        loop_scheduler.note_cli_cron_fire("s-native")
                        await anyio.sleep(0.05)
                    else:
                        await loop_scheduler._fire(token)
                ours = case != "cli_timer"
                assert len(recorder.calls) == ours
                assert closes == (["s-native"] if case == "suppressed" else [])
                assert (token in loop_scheduler._PENDING_BY_TOKEN) is recurring
                events = [e["event"] for e in logs]
                assert ("loop.fire_left_to_cli" in events) is not ours
                if recurring:
                    assert entry.generation == generation + 1  # re-armed
                    assert entry.iteration_count == ours
                elif not ours:
                    (expired,) = [e for e in logs if e["event"] == "loop.expired"]
                    assert expired["reason"] == "cli_fired_live"
            finally:
                tg.cancel_scope.cancel()

    @pytest.mark.parametrize("other_job", [False, True])
    async def test_1773_one_off_is_not_lost_when_the_session_closes_first(
        self, monkeypatch, other_job: bool
    ):
        """Left to Claude's timer, the one-off was dropped at once: a session
        that closed before the timer ran it lost the job. With a recurring job
        in the session too, the turn that opened may have been that one's."""
        open_session = True
        _patch_live(monkeypatch, alive=lambda sid: open_session, accepting=lambda _: 1)
        recorder = RunJobRecorder()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                for n in range(1 + other_job):
                    loop_scheduler.register_pending_cron(
                        session_id="s-native",
                        tool_use_id=f"tu-{n}",
                        cron_expression="*/5 * * * *",
                        recurring=bool(n),
                        prompt="job",
                        chat_id=316,
                    )
                    loop_scheduler.bind_upstream_id(f"tu-{n}", f"abcd123{n}")
                token = loop_scheduler.token_for_tool_use("tu-0")
                assert token is not None
                entry = loop_scheduler._PENDING_BY_TOKEN[token]
                if other_job:
                    entry.fire_at_wallclock = time.time()
                    loop_scheduler.note_cli_cron_fire("s-native")
                else:  # another session's fire, and one long before it is due
                    loop_scheduler.note_cli_cron_fire("s-other")
                    entry.fire_at_wallclock = time.time() + 600
                    loop_scheduler.note_cli_cron_fire("s-native")
                tg.start_soon(loop_scheduler._fire, token)
                await anyio.sleep(0.05)
                assert recorder.calls == []
                open_session = False
                with anyio.fail_after(5):
                    while token in loop_scheduler._PENDING_BY_TOKEN:
                        await anyio.sleep(0.01)
                assert len(recorder.calls) == 1
            finally:
                tg.cancel_scope.cancel()

    async def test_wakeup_alive_expires_cli_fired_live(self, monkeypatch):
        from structlog.testing import capture_logs

        recorder = RunJobRecorder()
        _patch_live(monkeypatch, accepting=lambda sid: True)
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = loop_scheduler.register_pending_wakeup(
                    session_id="s-wake",
                    tool_use_id="tw",
                    delay_seconds=600,
                    prompt="check",
                    chat_id=314,
                )
                with capture_logs() as logs:
                    await loop_scheduler._fire(token)
                assert recorder.calls == []
                assert token not in loop_scheduler._PENDING_BY_TOKEN
                expired = [e for e in logs if e["event"] == "loop.expired"]
                assert expired and expired[0]["reason"] == "cli_fired_live"
            finally:
                tg.cancel_scope.cancel()

    async def test_wakeup_dead_still_fires(self, monkeypatch):
        recorder = RunJobRecorder()
        _patch_live(monkeypatch, alive=lambda sid: False)
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = loop_scheduler.register_pending_wakeup(
                    session_id="s-dead",
                    tool_use_id="tw2",
                    delay_seconds=600,
                    prompt="check",
                    chat_id=315,
                )
                await loop_scheduler._fire(token)
                assert len(recorder.calls) == 1
            finally:
                tg.cancel_scope.cancel()

    async def test_wakeup_alive_but_not_accepting_still_fires_after_exit(
        self, monkeypatch
    ):
        """§13 amendment 3: a process in limbo / closing can't fire the wake
        itself — retry and fire once it has exited."""
        recorder = RunJobRecorder()
        alive_probes: list[str] = []

        def alive(sid):
            alive_probes.append(sid)
            return len(alive_probes) < 3

        _patch_live(monkeypatch, alive=alive, accepting=lambda sid: False)
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = loop_scheduler.register_pending_wakeup(
                    session_id="s-limbo",
                    tool_use_id="tw3",
                    delay_seconds=600,
                    prompt="check",
                    chat_id=316,
                )
                await loop_scheduler._fire(token)
                assert len(recorder.calls) == 1
                assert token not in loop_scheduler._PENDING_BY_TOKEN  # one-shot
            finally:
                tg.cancel_scope.cancel()

    async def test_max_iterations_enforced_across_live_closes(self, monkeypatch):
        from structlog.testing import capture_logs

        recorder = RunJobRecorder()
        _patch_live(monkeypatch, closeable=lambda sid: True)
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = loop_scheduler.register_pending_cron(
                    session_id="s-cap",
                    tool_use_id="tcap",
                    cron_expression="* * * * *",
                    prompt="tick",
                    recurring=True,
                    chat_id=317,
                    max_iterations=2,
                )
                with capture_logs() as logs:
                    for _ in range(3):
                        await loop_scheduler._fire(token)
                assert len(recorder.calls) == 2
                expired = [e for e in logs if e["event"] == "loop.expired"]
                assert expired[0]["reason"] == "max_iterations"
                assert expired[0]["iterations_completed"] == 2
            finally:
                tg.cancel_scope.cancel()

    async def test_duration_cap_enforced_while_session_busy(self, monkeypatch):
        recorder = RunJobRecorder()
        _patch_live(monkeypatch)
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = _register_simple_cron(chat_id=318, session_id="s")
                entry = loop_scheduler._PENDING_BY_TOKEN[token]
                done = anyio.Event()

                async def run_fire():
                    await loop_scheduler._fire(token)
                    done.set()

                tg.start_soon(run_fire)
                await anyio.sleep(0.03)
                # The loop has now run past max_total_duration_hours.
                entry.created_at_wallclock -= 5 * 3600
                with anyio.fail_after(2):
                    await done.wait()
                assert recorder.calls == []
                assert token not in loop_scheduler._PENDING_BY_TOKEN
            finally:
                tg.cancel_scope.cancel()

    async def test_busy_retry_never_double_fires_after_rearm(self, monkeypatch):
        """§13 amendment 4: a retry still asleep when the entry is re-armed
        (generation bump) bails instead of firing an extra iteration."""
        recorder = RunJobRecorder()
        idle = {"value": False}
        _patch_live(monkeypatch, closeable=lambda sid: idle["value"])
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = _register_simple_cron(chat_id=319, session_id="s")
                entry = loop_scheduler._PENDING_BY_TOKEN[token]
                done = anyio.Event()

                async def run_fire():
                    await loop_scheduler._fire(token)
                    done.set()

                tg.start_soon(run_fire)
                await anyio.sleep(0.03)
                entry.generation += 1  # re-armed elsewhere
                idle["value"] = True
                with anyio.fail_after(2):
                    await done.wait()
                assert recorder.calls == []
            finally:
                tg.cancel_scope.cancel()

    async def test_chat_busy_skips_before_live_check(self, monkeypatch):
        """§13 amendment 1: an open turn makes the chat busy, so the fire is
        skipped (``iteration_skipped_previous_running``) before D-D runs."""
        from structlog.testing import capture_logs

        recorder = RunJobRecorder()
        probes: list[str] = []
        _patch_live(monkeypatch, closeable=lambda sid: probes.append(sid) or True)
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(
                tg, recorder, FakeTransport(), 1, is_chat_busy=lambda _c: True
            )
            try:
                token = _register_simple_cron(chat_id=320, session_id="s")
                with capture_logs() as logs:
                    await loop_scheduler._fire(token)
                assert recorder.calls == []
                assert probes == []
                assert any(
                    e["event"] == "loop.iteration_skipped_previous_running"
                    for e in logs
                )
            finally:
                tg.cancel_scope.cancel()

    @pytest.mark.parametrize("kind", ["wakeup", "cron"])
    async def test_one_shot_retries_while_chat_busy(self, monkeypatch, kind):
        """#1287: a busy chat never completes a one-shot unrun; it fires once
        the chat is free."""
        recorder = RunJobRecorder()
        busy = {"value": True}
        _patch_live(monkeypatch, alive=lambda sid: False)
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(
                tg, recorder, FakeTransport(), 1, is_chat_busy=lambda _c: busy["value"]
            )
            try:
                if kind == "wakeup":
                    token = loop_scheduler.register_pending_wakeup(
                        session_id="s1287",
                        tool_use_id="t1287",
                        delay_seconds=60,
                        prompt="resume task",
                        chat_id=1287,
                    )
                else:
                    token = _register_simple_cron(
                        chat_id=1287, session_id="s1287", recurring=False
                    )
                tg.start_soon(loop_scheduler._fire, token)
                await anyio.sleep(0.05)
                assert recorder.calls == []
                assert loop_scheduler.active_count() == 1
                busy["value"] = False
                with anyio.fail_after(2):
                    while not recorder.calls:
                        await anyio.sleep(0.01)
                await anyio.sleep(0.03)
                assert len(recorder.calls) == 1
                assert token not in loop_scheduler._PENDING_BY_TOKEN
            finally:
                tg.cancel_scope.cancel()

    @pytest.mark.parametrize("failure", ["notify_none", "notify_raises", "run_raises"])
    async def test_one_shot_retries_after_failed_attempt(self, monkeypatch, failure):
        """#1287: a failed notice or a raised run_job retries the one-shot
        instead of expiring it as ``one_shot_complete``."""
        attempts = {"n": 0}
        runs: list[tuple] = []

        class FlakyTransport(FakeTransport):
            async def send(self, *, channel_id, message, options=None, **_):
                attempts["n"] += 1
                if attempts["n"] == 1 and failure == "notify_none":
                    return None
                if attempts["n"] == 1 and failure == "notify_raises":
                    raise RuntimeError("telegram down")
                return await super().send(
                    channel_id=channel_id, message=message, options=options
                )

        async def run_job(*args, **kwargs):
            if failure == "run_raises" and attempts["n"] == 1:
                raise RuntimeError("boom")
            runs.append(args)

        _patch_live(monkeypatch, alive=lambda sid: False)
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, run_job, FlakyTransport(), 1)
            try:
                token = loop_scheduler.register_pending_wakeup(
                    session_id="s1287b",
                    tool_use_id="t1287b",
                    delay_seconds=60,
                    prompt="resume task",
                    chat_id=1288,
                )
                with anyio.fail_after(2):
                    await loop_scheduler._fire(token)
                assert attempts["n"] == 2
                assert len(runs) == 1
                assert token not in loop_scheduler._PENDING_BY_TOKEN
            finally:
                tg.cancel_scope.cancel()


class TestCancelReason:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    async def test_cancel_by_token_logs_reason(self):
        from structlog.testing import capture_logs

        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                token = _register_simple_cron(chat_id=330)
                other = _register_simple_cron(chat_id=331)
                with capture_logs() as logs:
                    loop_scheduler.cancel_by_token(token, reason="cron_delete")
                    loop_scheduler.cancel_by_token(other)
                reasons = [e["reason"] for e in logs if e["event"] == "loop.cancelled"]
                assert reasons == ["cron_delete", "user_cancel"]
            finally:
                tg.cancel_scope.cancel()


class TestBindSuppression:
    """#925 D-E: a CLI-accepted job marks its session cron-suppressed."""

    @pytest.fixture(autouse=True)
    def _cleanup(self):
        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    async def test_bind_upstream_id_marks_cron_suppressed(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                _register_simple_cron(
                    chat_id=340, session_id="sess-bind", tool_use_id="tu-bind"
                )
                assert loop_scheduler.cron_suppressed_until("sess-bind") is None
                loop_scheduler.bind_upstream_id("tu-bind", "abcd1234")
                until = loop_scheduler.cron_suppressed_until("sess-bind")
                assert until is not None
                assert until - time.time() == pytest.approx(
                    loop_scheduler.CLI_CRON_MAX_AGE_S, abs=60
                )
            finally:
                tg.cancel_scope.cancel()

    async def test_bind_upstream_id_no_suppression_when_own_schedule_false(
        self, monkeypatch
    ):
        monkeypatch.setattr(loop_scheduler, "own_schedule_enabled", lambda: False)
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                _register_simple_cron(
                    chat_id=341, session_id="sess-ks", tool_use_id="tu-ks"
                )
                loop_scheduler.bind_upstream_id("tu-ks", "abcd1234")
                assert loop_scheduler.cron_suppressed_until("sess-ks") is None
                entry = loop_scheduler.pending_for_chat(341)[0]
                assert entry.upstream_cron_id == "abcd1234"
            finally:
                tg.cancel_scope.cancel()


# ── #926: per-loop cancel sentinel + cron suppression (rc20) ───────────


class TestScopedCancelSentinel:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    async def test_loop_registered_after_cancel_fires(self, monkeypatch):
        """The 04:27:00 evidence: a loop created after /cancel in the same
        session must fire, not expire ``do_not_resume``."""
        from structlog.testing import capture_logs

        recorder = RunJobRecorder()
        monkeypatch.setattr(loop_scheduler, "_is_session_alive_safe", lambda s: False)
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                first = _register_simple_cron(
                    chat_id=400, session_id="S", tool_use_id="tu-a"
                )
                loop_scheduler.cancel_by_token(first)
                await anyio.sleep(0.01)  # a later wall-clock instant
                second = _register_simple_cron(
                    chat_id=400, session_id="S", tool_use_id="tu-b"
                )
                with capture_logs() as logs:
                    await loop_scheduler._fire(second)
                assert len(recorder.calls) == 1
                assert any(e["event"] == "loop.fired_ok" for e in logs)
                assert not any(
                    e["event"] == "loop.expired" and e["reason"] == "do_not_resume"
                    for e in logs
                )
            finally:
                tg.cancel_scope.cancel()

    async def test_entry_created_before_cancel_is_blocked(self):
        recorder = RunJobRecorder()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = _register_simple_cron(chat_id=401, session_id="S2")
                entry = loop_scheduler._PENDING_BY_TOKEN[token]
                loop_scheduler._DO_NOT_RESUME_AT["S2"] = entry.created_at_wallclock + 1
                await loop_scheduler._fire(token)
                assert recorder.calls == []
                assert token not in loop_scheduler._PENDING_BY_TOKEN
            finally:
                tg.cancel_scope.cancel()

    def test_sentinel_pruned_after_7_days(self):
        old = time.time() - loop_scheduler.CLI_CRON_MAX_AGE_S - 10
        loop_scheduler._DO_NOT_RESUME_AT["old"] = old
        loop_scheduler._DO_NOT_RESUME_AT["new"] = time.time()
        loop_scheduler._prune_sentinels()
        assert not loop_scheduler.is_do_not_resume("old")
        assert loop_scheduler.is_do_not_resume("new")

    def test_is_do_not_resume_truthiness_unchanged(self):
        assert not loop_scheduler.is_do_not_resume("s")
        loop_scheduler.mark_do_not_resume("s")
        assert loop_scheduler.is_do_not_resume("s")
        at = loop_scheduler._DO_NOT_RESUME_AT["s"]
        loop_scheduler.mark_do_not_resume("s")  # idempotent: time kept
        assert loop_scheduler._DO_NOT_RESUME_AT["s"] == at


class TestCronSuppression:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    async def test_cancel_without_upstream_id_does_not_suppress(self):
        """The post-#925 normal case: the CronCreate was declined, so the
        CLI holds nothing and the resumed session keeps scheduling."""
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                token = _register_simple_cron(chat_id=410, session_id="S")
                loop_scheduler.cancel_by_token(token)
                assert loop_scheduler.cron_suppressed_until("S") is None
            finally:
                tg.cancel_scope.cancel()

    async def test_cancel_with_upstream_id_suppresses_until_created_plus_7d(
        self, monkeypatch
    ):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                token = _register_simple_cron(
                    chat_id=411, session_id="S", tool_use_id="tu-up"
                )
                entry = loop_scheduler._PENDING_BY_TOKEN[token]
                # Bind with suppression off so only the cancel marks it.
                monkeypatch.setattr(
                    loop_scheduler, "own_schedule_enabled", lambda: False
                )
                loop_scheduler.bind_upstream_id("tu-up", "6a9af2cb")
                assert loop_scheduler.cron_suppressed_until("S") is None
                monkeypatch.setattr(
                    loop_scheduler, "own_schedule_enabled", lambda: True
                )
                loop_scheduler.cancel_by_token(token)
                assert loop_scheduler.cron_suppressed_until("S") == pytest.approx(
                    entry.created_at_wallclock + loop_scheduler.CLI_CRON_MAX_AGE_S
                )
            finally:
                tg.cancel_scope.cancel()

    async def test_cancel_marks_nothing_when_own_schedule_false(self, monkeypatch):
        """§13 amendment 4 (#926): the kill switch marks no suppression."""
        monkeypatch.setattr(loop_scheduler, "own_schedule_enabled", lambda: False)
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                token = _register_simple_cron(
                    chat_id=412, session_id="S", tool_use_id="tu-ks"
                )
                loop_scheduler.bind_upstream_id("tu-ks", "6a9af2cb")
                loop_scheduler.cancel_by_token(token)
                assert loop_scheduler.cron_suppressed_until("S") is None
            finally:
                tg.cancel_scope.cancel()

    def test_native_cron_delete_clears_that_id_only(self):
        now = time.time()
        loop_scheduler.mark_cron_suppressed(
            "S", "aaaa1111", until=now + 100, source="t"
        )
        loop_scheduler.mark_cron_suppressed("S", "bbbb2222", until=now + 50, source="t")
        assert loop_scheduler.clear_cron_suppressed("S", "aaaa1111")
        assert loop_scheduler.cron_suppressed_until("S") == pytest.approx(now + 50)
        assert loop_scheduler.clear_cron_suppressed("S", "bbbb2222")
        assert loop_scheduler.cron_suppressed_until("S") is None
        assert not loop_scheduler.clear_cron_suppressed("S", "bbbb2222")

    async def test_native_cron_delete_via_cancel_by_upstream_id_ends_unsuppressed(
        self,
    ):
        """§13 amendment 1: the clear runs after the cancel's mark."""
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                _register_simple_cron(chat_id=413, session_id="S", tool_use_id="tu-d")
                loop_scheduler.bind_upstream_id("tu-d", "6a9af2cb")
                assert loop_scheduler.cron_suppressed_until("S") is not None
                assert loop_scheduler.cancel_by_upstream_id("6a9af2cb")
                assert loop_scheduler.cron_suppressed_until("S") is None
            finally:
                tg.cancel_scope.cancel()

    def test_suppression_expires_and_prunes(self):
        now = time.time()
        loop_scheduler._CRON_SUPPRESSED["S"] = {"aaaa1111": now - 1}
        assert loop_scheduler.cron_suppressed_until("S") is None
        assert "S" not in loop_scheduler._CRON_SUPPRESSED
        # A past ``until`` is never recorded.
        assert not loop_scheduler.mark_cron_suppressed(
            "S", "x", until=now - 1, source="t"
        )

    def test_mark_keeps_the_later_until(self):
        now = time.time()
        loop_scheduler.mark_cron_suppressed("S", "id", until=now + 100, source="t")
        assert not loop_scheduler.mark_cron_suppressed(
            "S", "id", until=now + 50, source="t"
        )
        assert loop_scheduler.cron_suppressed_until("S") == pytest.approx(now + 100)

    def test_native_placeholder_suppression_expires_only_by_time(self, monkeypatch):
        """#926 §14 item 1 / §13b amendment 1: the detector's ``native``
        placeholder can't be named by a CronDelete — only time clears it.
        Independent of whether the detector is live."""
        now = time.time()
        loop_scheduler.mark_cron_suppressed(
            "S", "native", until=now + 100, source="native_fire"
        )
        assert not loop_scheduler.cancel_by_upstream_id("native")
        assert loop_scheduler.cron_suppressed_until("S") == pytest.approx(now + 100)
        monkeypatch.setattr(loop_scheduler.time, "time", lambda: now + 101)
        assert loop_scheduler.cron_suppressed_until("S") is None


class TestSuppressionPersistence:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    async def test_v1_list_migrates_to_sentinel_and_suppression(self, tmp_path):
        import json

        from structlog.testing import capture_logs

        state_path = tmp_path / "active_loops.json"
        state_path.write_text(
            json.dumps(
                {"schema_version": 1, "entries": [], "do_not_resume": ["S1", "S2"]}
            )
        )
        with capture_logs() as logs:
            async with anyio.create_task_group() as tg:
                loop_scheduler.install(
                    tg, _noop_run_job, FakeTransport(), 1, state_path=state_path
                )
                tg.cancel_scope.cancel()
        assert loop_scheduler.is_do_not_resume("S1")
        until = loop_scheduler.cron_suppressed_until("S2")
        assert until is not None
        assert until - time.time() == pytest.approx(
            loop_scheduler.CLI_CRON_MAX_AGE_S, abs=60
        )
        marks = [e for e in logs if e["event"] == "loop.cron_suppressed_marked"]
        assert sorted(m["session"] for m in marks) == ["S1", "S2"]
        assert {m["source"] for m in marks} == {"restore_v1"}
        # Written back in the new shape, so a second restart doesn't re-migrate.
        raw = json.loads(state_path.read_text())
        assert set(raw["do_not_resume_at"]) == {"S1", "S2"}

    async def test_restored_entry_with_upstream_id_marks_suppression(self, tmp_path):
        state_path = tmp_path / "active_loops.json"
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(
                tg, _noop_run_job, FakeTransport(), 1, state_path=state_path
            )
            try:
                _register_simple_cron(chat_id=420, session_id="S", tool_use_id="tu-r")
                loop_scheduler.bind_upstream_id("tu-r", "6a9af2cb")
            finally:
                tg.cancel_scope.cancel()
        # Simulate a pre-rc20 file: the entry has an upstream id, no record.
        import json

        raw = json.loads(state_path.read_text())
        raw.pop("cron_suppressed", None)
        raw.pop("do_not_resume_at", None)
        state_path.write_text(json.dumps(raw))
        loop_scheduler.uninstall()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(
                tg, _noop_run_job, FakeTransport(), 1, state_path=state_path
            )
            tg.cancel_scope.cancel()
        assert loop_scheduler.cron_suppressed_until("S") is not None

    async def test_written_file_keeps_do_not_resume_list_for_rc19_reader(
        self, tmp_path
    ):
        import json

        state_path = tmp_path / "active_loops.json"
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(
                tg, _noop_run_job, FakeTransport(), 1, state_path=state_path
            )
            try:
                token = _register_simple_cron(chat_id=421, session_id="S")
                loop_scheduler.cancel_by_token(token)
            finally:
                tg.cancel_scope.cancel()
        raw = json.loads(state_path.read_text())
        assert raw["schema_version"] == 1
        assert isinstance(raw["do_not_resume"], list)
        assert raw["do_not_resume"] == ["S"]
        assert isinstance(raw["do_not_resume_at"], dict)

    async def test_round_trip_suppression(self, tmp_path):
        state_path = tmp_path / "active_loops.json"
        until = time.time() + 1000
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(
                tg, _noop_run_job, FakeTransport(), 1, state_path=state_path
            )
            loop_scheduler.mark_cron_suppressed(
                "S", "abcd1234", until=until, source="t"
            )
            loop_scheduler.mark_do_not_resume("S")
            tg.cancel_scope.cancel()
        at = loop_scheduler._DO_NOT_RESUME_AT["S"]
        loop_scheduler.uninstall()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(
                tg, _noop_run_job, FakeTransport(), 1, state_path=state_path
            )
            tg.cancel_scope.cancel()
        assert loop_scheduler.cron_suppressed_until("S") == pytest.approx(until)
        assert loop_scheduler._DO_NOT_RESUME_AT["S"] == pytest.approx(at)


# ── #925 review: the wake cap also expires Untether wake-up entries ─────


class TestExpireWakeupsForSession:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    @staticmethod
    def _wakeup(session_id: str, tool_use_id: str, chat_id: int = 360) -> str:
        return loop_scheduler.register_pending_wakeup(
            session_id=session_id,
            tool_use_id=tool_use_id,
            delay_seconds=600.0,
            prompt="check again",
            chat_id=chat_id,
        )

    async def test_expires_only_this_sessions_wakeups(self, tmp_path: Path):
        from structlog.testing import capture_logs

        state_path = tmp_path / "active_loops.json"
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(
                tg, _noop_run_job, FakeTransport(), 1, state_path=state_path
            )
            try:
                mine = self._wakeup("sess-cap", "tu-w1")
                other = self._wakeup("sess-other", "tu-w2")
                cron = _register_simple_cron(
                    chat_id=360, session_id="sess-cap", tool_use_id="tu-c1"
                )
                with capture_logs() as logs:
                    count = loop_scheduler.expire_wakeups_for_session(
                        "sess-cap", reason="wake_cap"
                    )
                assert count == 1
                tokens = {e.token for e in loop_scheduler.pending_for_chat(360)}
                assert tokens == {other, cron}
                assert loop_scheduler.next_fire_for_session("sess-cap") is not None
                expired = [e for e in logs if e["event"] == "loop.expired"]
                assert [(e["loop"], e["reason"]) for e in expired] == [
                    (mine, "wake_cap")
                ]
                # Persisted: the expired wake-up is gone from the state file.
                assert mine.encode() not in state_path.read_bytes()
                assert cron.encode() in state_path.read_bytes()
            finally:
                tg.cancel_scope.cancel()

    async def test_unknown_session_is_noop(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                self._wakeup("sess-a", "tu-a")
                assert loop_scheduler.expire_wakeups_for_session("sess-zzz") == 0
                assert loop_scheduler.active_count() == 1
            finally:
                tg.cancel_scope.cancel()

    async def test_noop_when_own_schedule_false(self, monkeypatch):
        monkeypatch.setattr(loop_scheduler, "own_schedule_enabled", lambda: False)
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                self._wakeup("sess-ks", "tu-ks")
                assert loop_scheduler.expire_wakeups_for_session("sess-ks") == 0
                assert loop_scheduler.active_count() == 1
            finally:
                tg.cancel_scope.cancel()

    async def test_expired_wakeup_never_fires(self, monkeypatch):
        recorder = RunJobRecorder()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, FakeTransport(), 1)
            try:
                token = loop_scheduler.register_pending_wakeup(
                    session_id="sess-fire",
                    tool_use_id="tu-fire",
                    delay_seconds=0.2,
                    prompt="wake",
                    chat_id=361,
                )
                loop_scheduler.expire_wakeups_for_session("sess-fire")
                await loop_scheduler._fire(token)
                await anyio.sleep(0.4)
                assert recorder.calls == []
            finally:
                tg.cancel_scope.cancel()


# ── #1004: a loop that ends at a cap says so ────────────────────────────


class TestExpiryNotice:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    @staticmethod
    def _cron(chat_id: int, **kwargs: Any) -> loop_scheduler._LoopEntry:
        token = loop_scheduler.register_pending_cron(
            session_id=kwargs.pop("session_id", "sess-cap"),
            tool_use_id=kwargs.pop("tool_use_id", "tu-cap"),
            cron_expression="*/5 * * * *",
            prompt="check deploy",
            recurring=True,
            chat_id=chat_id,
            **kwargs,
        )
        return loop_scheduler._PENDING_BY_TOKEN[token]

    @staticmethod
    def _notices(transport: FakeTransport) -> list[str]:
        return [text for _, text, _ in transport.sent if "/loop · iter" not in text]

    async def test_max_iterations_notice_follows_the_last_answer(self):
        """The run's answer is out before the notice: ``_RUN_JOB`` is awaited
        to completion before the entry expires."""
        transport = FakeTransport()

        async def run_job(chat_id, *_args, **_kwargs):
            await anyio.sleep(0.05)
            await transport.send(
                channel_id=chat_id, message=type("M", (), {"text": "ANSWER"})()
            )

        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, run_job, transport, 1)
            try:
                entry = self._cron(370, thread_id=7, max_iterations=1)
                await loop_scheduler._fire(entry.token)
                await anyio.wait_all_tasks_blocked()
                texts = [text for _, text, _ in transport.sent]
                assert texts[0].endswith("/loop · iter 1/1")
                assert texts[1] == "ANSWER"
                assert texts[2] == (
                    "\N{ALARM CLOCK} Loop finished — it reached its limit of "
                    "1 run. Send /loop again to start another."
                )
                assert len(texts) == 3
                channel_id, _, options = transport.sent[2]
                assert channel_id == 370
                assert options.notify is False
                assert options.thread_id == 7
            finally:
                tg.cancel_scope.cancel()

    async def test_one_shot_dropped_at_a_cap_is_not_called_a_loop(self):
        """A one-shot scheduled past the duration cap never runs, so its
        notice must not say a loop finished."""
        recorder = RunJobRecorder()
        transport = FakeTransport()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, transport, 1)
            try:
                entry = self._cron(372, max_total_duration_hours=4)
                entry.recurring = False
                entry.created_at_wallclock -= 5 * 3600
                await loop_scheduler._fire(entry.token)
                await anyio.wait_all_tasks_blocked()
                assert recorder.calls == []
                assert self._notices(transport) == [
                    "\N{ALARM CLOCK} Scheduled run cancelled — it reached its "
                    "time limit of 4 hours. Ask again to reschedule it."
                ]
            finally:
                tg.cancel_scope.cancel()

    async def test_cap_reached_at_next_fire_notifies_once(self):
        recorder = RunJobRecorder()
        transport = FakeTransport()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, recorder, transport, 1)
            try:
                entry = self._cron(371, max_iterations=3)
                entry.iteration_count = 3
                await loop_scheduler._fire(entry.token)
                # A second expiry of the same entry adds nothing.
                loop_scheduler._expire(entry, reason="max_iterations")
                await anyio.wait_all_tasks_blocked()
                assert recorder.calls == []
                assert self._notices(transport) == [
                    "\N{ALARM CLOCK} Loop finished — it reached its limit of "
                    "3 runs. Send /loop again to start another."
                ]
            finally:
                tg.cancel_scope.cancel()

    async def test_duration_cap_notice(self):
        transport = FakeTransport()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, transport, 1)
            try:
                entry = self._cron(372, max_total_duration_hours=4)
                entry.created_at_wallclock = time.time() - 4 * 3600 - 1
                await loop_scheduler._fire(entry.token)
                await anyio.wait_all_tasks_blocked()
                assert self._notices(transport) == [
                    "\N{ALARM CLOCK} Loop finished — it reached its time limit "
                    "of 4 hours. Send /loop again to start another."
                ]
            finally:
                tg.cancel_scope.cancel()

    async def test_expiry_notice(self):
        transport = FakeTransport()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, transport, 1)
            try:
                entry = self._cron(373, expiry_days=7)
                entry.created_at_wallclock -= 7 * 86_400
                entry.expires_at_wallclock -= 7 * 86_400
                await loop_scheduler._fire(entry.token)
                await anyio.wait_all_tasks_blocked()
                assert self._notices(transport) == [
                    "\N{ALARM CLOCK} Loop finished — it expired 7 days after "
                    "it was created. Send /loop again to start another."
                ]
            finally:
                tg.cancel_scope.cancel()

    async def test_unparseable_cron_notice(self, monkeypatch):
        transport = FakeTransport()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, transport, 1)
            try:
                entry = self._cron(374)
                monkeypatch.setattr(
                    loop_scheduler, "_next_cron_fire", lambda _e, **_kw: None
                )
                loop_scheduler._rearm_or_expire(entry)
                await anyio.wait_all_tasks_blocked()
                assert self._notices(transport) == [
                    "\N{ALARM CLOCK} Loop finished — it has a schedule that "
                    "could not be read. Send /loop again to start another."
                ]
            finally:
                tg.cancel_scope.cancel()

    async def test_wakeup_past_a_cap_gets_the_wakeup_wording(self):
        transport = FakeTransport()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, transport, 1)
            try:
                token = loop_scheduler.register_pending_wakeup(
                    session_id="sess-w",
                    tool_use_id="tu-w",
                    delay_seconds=600.0,
                    prompt="wake",
                    chat_id=375,
                    max_total_duration_hours=1,
                )
                entry = loop_scheduler._PENDING_BY_TOKEN[token]
                entry.created_at_wallclock = time.time() - 3601
                await loop_scheduler._fire(token)
                await anyio.wait_all_tasks_blocked()
                assert self._notices(transport) == [
                    "\N{ALARM CLOCK} Scheduled wake-up cancelled — it reached "
                    "its time limit of 1 hour. Reply to continue."
                ]
            finally:
                tg.cancel_scope.cancel()

    @pytest.mark.parametrize(
        "reason",
        ["user_cancel", "do_not_resume", "cli_fired_live", "one_shot_complete"],
    )
    async def test_silent_reasons_post_nothing(self, reason: str):
        transport = FakeTransport()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, transport, 1)
            try:
                entry = self._cron(376)
                loop_scheduler._expire(entry, reason=reason)
                await anyio.wait_all_tasks_blocked()
                assert entry.cancelled is True
                assert transport.sent == []
            finally:
                tg.cancel_scope.cancel()

    async def test_user_cancel_posts_nothing(self):
        transport = FakeTransport()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, transport, 1)
            try:
                self._cron(377)
                assert loop_scheduler.cancel_pending_for_chat(377) == 1
                await anyio.wait_all_tasks_blocked()
                assert transport.sent == []
            finally:
                tg.cancel_scope.cancel()

    async def test_wake_cap_close_posts_no_second_notice(self):
        """The bridge already announces a wake cap; the entries it expires
        stay silent — and so does a later fire of one of them."""
        transport = FakeTransport()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, transport, 1)
            try:
                token = loop_scheduler.register_pending_wakeup(
                    session_id="sess-wc",
                    tool_use_id="tu-wc",
                    delay_seconds=600.0,
                    prompt="wake",
                    chat_id=378,
                )
                entry = loop_scheduler._PENDING_BY_TOKEN[token]
                assert loop_scheduler.expire_wakeups_for_session("sess-wc") == 1
                # Over a cap too, but already expired: nothing more to say.
                entry.created_at_wallclock = 0.0
                await loop_scheduler._fire(token)
                loop_scheduler._expire(entry, reason="max_total_duration")
                await anyio.wait_all_tasks_blocked()
                assert transport.sent == []
            finally:
                tg.cancel_scope.cancel()

    async def test_send_failure_is_logged_and_swallowed(self):
        from structlog.testing import capture_logs

        class BrokenTransport(FakeTransport):
            async def send(self, **_):
                raise RuntimeError("telegram down")

        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, BrokenTransport(), 1)
            try:
                entry = self._cron(379, max_iterations=2)
                with capture_logs() as logs:
                    loop_scheduler._expire(entry, reason="max_iterations")
                    await anyio.wait_all_tasks_blocked()
                failed = [e for e in logs if e["event"] == "loop.expiry_notice_failed"]
                assert len(failed) == 1
                assert failed[0]["loop"] == entry.token
                assert failed[0]["reason"] == "max_iterations"
                assert failed[0]["error_type"] == "RuntimeError"
                assert entry.token not in loop_scheduler._PENDING_BY_TOKEN
            finally:
                tg.cancel_scope.cancel()

    async def test_expire_after_uninstall_posts_nothing(self):
        transport = FakeTransport()
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, transport, 1)
            try:
                entry = self._cron(380)
                loop_scheduler.uninstall()
                entry.cancelled = False
                loop_scheduler._expire(entry, reason="max_iterations")
                await anyio.wait_all_tasks_blocked()
                assert transport.sent == []
            finally:
                tg.cancel_scope.cancel()


# ── #925 review: CronDelete ownership ───────────────────────────────────


class TestCancelOwned:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        loop_scheduler.uninstall()
        yield
        loop_scheduler.uninstall()

    async def test_owner_session_cancels(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                token = _register_simple_cron(chat_id=370, session_id="sess-own")
                assert loop_scheduler.cancel_owned_by_token(
                    token, session_id="sess-own", chat_id=370
                )
                assert loop_scheduler.active_count() == 0
            finally:
                tg.cancel_scope.cancel()

    @pytest.mark.parametrize(
        ("session_id", "chat_id"),
        [("sess-intruder", 370), ("sess-intruder", 999), (None, 370), (None, None)],
    )
    async def test_foreign_or_unknown_caller_refused(self, session_id, chat_id):
        from structlog.testing import capture_logs

        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                token = _register_simple_cron(chat_id=370, session_id="sess-own")
                with capture_logs() as logs:
                    assert not loop_scheduler.cancel_owned_by_token(
                        token, session_id=session_id, chat_id=chat_id
                    )
                assert loop_scheduler.active_count() == 1
                assert not loop_scheduler.is_do_not_resume("sess-own")
                events = [e["event"] for e in logs]
                assert "loop.cron_delete_foreign_token" in events
                assert "loop.cancelled" not in events
            finally:
                tg.cancel_scope.cancel()

    async def test_unknown_token_returns_false_without_foreign_log(self):
        from structlog.testing import capture_logs

        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                with capture_logs() as logs:
                    assert not loop_scheduler.cancel_owned_by_token(
                        "ut_loop_deadbeef", session_id="s", chat_id=1
                    )
                assert not [
                    e for e in logs if e["event"] == "loop.cron_delete_foreign_token"
                ]
            finally:
                tg.cancel_scope.cancel()

    async def test_unbound_entry_falls_back_to_chat(self):
        """An entry with no session bound belongs to its chat."""
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                token = _register_simple_cron(chat_id=371, session_id="sess-x")
                loop_scheduler._PENDING_BY_TOKEN[token].resume_token = ""
                assert not loop_scheduler.cancel_owned_by_token(
                    token, session_id="sess-y", chat_id=999
                )
                assert loop_scheduler.cancel_owned_by_token(
                    token, session_id="sess-y", chat_id=371
                )
            finally:
                tg.cancel_scope.cancel()

    async def test_upstream_id_cancel_scoped_to_session(self):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, _noop_run_job, FakeTransport(), 1)
            try:
                _register_simple_cron(
                    chat_id=372, session_id="sess-own", tool_use_id="tu-up"
                )
                loop_scheduler.bind_upstream_id("tu-up", "abcd1234")
                assert not loop_scheduler.cancel_by_upstream_id(
                    "abcd1234", session_id="sess-intruder"
                )
                assert loop_scheduler.active_count() == 1
                assert loop_scheduler.cancel_by_upstream_id(
                    "abcd1234", session_id="sess-own"
                )
                assert loop_scheduler.active_count() == 0
            finally:
                tg.cancel_scope.cancel()


@pytest.mark.parametrize(
    ("utc_start", "expression", "hours"),
    [
        ("2026-04-04T14:30:00+00:00", "0 9 * * *", 8.5),
        ("2026-10-03T15:30:00+00:00", "0 9 * * *", 6.5),
        ("2026-04-04T15:59:00+00:00", "* * * * *", 1 / 60),
        ("2026-04-04T15:55:00+00:00", "*/5 * * * *", 5 / 60),
        # During the second 02:00 hour, use the still-upcoming 02:30.
        ("2026-04-04T16:15:00+00:00", "30 2 * * *", 0.25),
        # 02:30 is skipped when Melbourne springs forward.
        ("2026-10-03T15:30:00+00:00", "30 2 * * *", 24),
    ],
)
def test_loop_cron_elapsed_time_across_dst(monkeypatch, utc_start, expression, hours):
    from types import SimpleNamespace

    start = datetime.datetime.fromisoformat(utc_start).timestamp()
    monkeypatch.setattr(
        loop_scheduler,
        "time",
        SimpleNamespace(time=lambda: start, monotonic=lambda: 10),
    )
    monkeypatch.setattr(
        loop_scheduler,
        "_DEFAULT_TIMEZONE",
        lambda: "Australia/Melbourne",
    )
    assert loop_scheduler._next_cron_fire(expression) == 10 + hours * 3600


@pytest.mark.parametrize(
    ("zone", "utc_start", "expression", "seconds"),
    [
        ("Australia/Melbourne", "2026-04-04T15:59:00+00:00", "0 * * * *", 60),
        (
            "Australia/Lord_Howe",
            "2026-04-04T14:30:20.123456+00:00",
            "*/30 * * * *",
            1779.8765438,
        ),
    ],
)
def test_cron_finds_repeated_hour_with_fractional_clock(
    monkeypatch, zone, utc_start, expression, seconds
):
    from types import SimpleNamespace

    start = datetime.datetime.fromisoformat(utc_start).timestamp()
    if zone == "Australia/Lord_Howe":
        start += 0.0000002
    monkeypatch.setattr(
        loop_scheduler,
        "time",
        SimpleNamespace(time=lambda: start, monotonic=lambda: 10),
    )
    monkeypatch.setattr(loop_scheduler, "_DEFAULT_TIMEZONE", lambda: zone)
    assert loop_scheduler._next_cron_fire(expression) == pytest.approx(10 + seconds)


def _freeze(monkeypatch, utc: str) -> None:
    from types import SimpleNamespace

    start = datetime.datetime.fromisoformat(utc).timestamp()
    monkeypatch.setattr(
        loop_scheduler,
        "time",
        SimpleNamespace(time=lambda: start, monotonic=lambda: 10),
    )


def test_fixed_time_loop_runs_once_when_the_hour_repeats(monkeypatch):
    """Melbourne 02:30 on 5 April 2026 happens twice; a daily loop that ran
    at the first one is next due the following day."""
    _freeze(monkeypatch, "2026-04-04T15:30:00+00:00")  # 02:30 AEDT
    monkeypatch.setattr(
        loop_scheduler, "_DEFAULT_TIMEZONE", lambda: "Australia/Melbourne"
    )
    assert loop_scheduler._next_cron_fire("30 2 * * *") == 10 + 25 * 3600


def test_one_shot_ignores_default_timezone(monkeypatch):
    """Claude pins a one-shot's date and time from the host clock."""
    now = datetime.datetime(2026, 12, 22, 14, 28).astimezone()  # host local
    _freeze(monkeypatch, now.isoformat())
    host_hours = now.utcoffset().total_seconds() / 3600
    other = "Etc/GMT-14" if host_hours < 1 else "Etc/GMT+12"
    monkeypatch.setattr(loop_scheduler, "_DEFAULT_TIMEZONE", lambda: other)
    expression = "30 14 22 12 *"
    assert loop_scheduler._next_cron_fire(expression, recurring=False) == 10 + 120
    assert loop_scheduler._next_cron_fire(expression) != 10 + 120


async def test_loop_cron_overdue_after_suspend(monkeypatch):
    from unittest.mock import AsyncMock

    async with anyio.create_task_group() as tg:
        loop_scheduler.install(tg, RunJobRecorder(), FakeTransport(), 1)
        try:
            token = _register_simple_cron()
            entry = loop_scheduler._PENDING_BY_TOKEN[token]
            entry.fire_at_monotonic = time.monotonic() + 3600
            entry.fire_at_wallclock = time.time() - 1
            fire = AsyncMock()
            monkeypatch.setattr(loop_scheduler, "_fire", fire)
            with anyio.fail_after(0.5):
                await loop_scheduler._arm_timer(token, entry.generation)
            fire.assert_awaited_once_with(token)
        finally:
            tg.cancel_scope.cancel()
            loop_scheduler.uninstall()


@pytest.mark.parametrize("live_session", [False, True])
@pytest.mark.parametrize(
    ("expression", "job_s", "next_in_s"),
    [
        # Done within the minute: the next minute, as before.
        ("* * * * *", 50, 10),
        # A minute passed while the job's session was open: at once.
        ("* * * * *", 70, 0),
        # Several passed: still one run, not one per missed minute.
        ("* * * * *", 250, 0),
        # Nothing was due meanwhile.
        ("*/5 * * * *", 70, 230),
        ("*/5 * * * *", 310, 0),
    ],
)
async def test_1951_loop_runs_at_once_after_a_time_missed_during_its_own_job(
    monkeypatch, live_session: bool, expression: str, job_s: int, next_in_s: int
):
    from types import SimpleNamespace

    clock = {"now": datetime.datetime(2026, 6, 1, 9, 0).timestamp()}
    offset = clock["now"] - 1000
    monkeypatch.setattr(
        loop_scheduler,
        "time",
        SimpleNamespace(
            time=lambda: clock["now"], monotonic=lambda: clock["now"] - offset
        ),
    )

    async def run_job(*_args, **_kwargs):
        clock["now"] += job_s

    if live_session:
        _patch_live(monkeypatch, closeable=lambda _sid: True)
    async with anyio.create_task_group() as tg:
        loop_scheduler.install(tg, run_job, FakeTransport(), 1)
        try:
            token = _register_simple_cron(cron_expression=expression)
            entry = loop_scheduler._PENDING_BY_TOKEN[token]
            # The computer slept through the hours before this run: they
            # aren't caught up.
            entry.fire_at_wallclock = clock["now"] - 3 * 3600
            await loop_scheduler._fire(token)
            assert entry.iteration_count == 1
            assert entry.fire_at_wallclock - clock["now"] == next_in_s
        finally:
            tg.cancel_scope.cancel()
            loop_scheduler.uninstall()


@pytest.mark.parametrize("live_session", [False, True])
@pytest.mark.parametrize("notice_sent", [True, False])
async def test_1951_time_passed_before_the_job_started_is_not_caught_up(
    monkeypatch, live_session: bool, notice_sent: bool
):
    """A slow notice, or closing the live session, isn't the job's own time."""
    from types import SimpleNamespace

    clock = {"now": datetime.datetime(2026, 6, 1, 9, 0, 58).timestamp()}
    offset = clock["now"] - 1000
    monkeypatch.setattr(
        loop_scheduler,
        "time",
        SimpleNamespace(
            time=lambda: clock["now"], monotonic=lambda: clock["now"] - offset
        ),
    )

    class SlowTransport(FakeTransport):
        async def send(self, **kwargs):
            clock["now"] += 2  # 09:01:01, or 09:01:00 without a close
            return await super().send(**kwargs) if notice_sent else None

    async def run_job(*_args, **_kwargs):
        clock["now"] += 5

    if live_session:

        def close(_sid):
            clock["now"] += 1
            return True

        _patch_live(monkeypatch, closeable=lambda _sid: True, close_result=close)
    async with anyio.create_task_group() as tg:
        loop_scheduler.install(tg, run_job, SlowTransport(), 1)
        try:
            token = _register_simple_cron(cron_expression="* * * * *")
            entry = loop_scheduler._PENDING_BY_TOKEN[token]
            await loop_scheduler._fire(token)
            assert entry.iteration_count == int(notice_sent)
            at = datetime.datetime.fromtimestamp(entry.fire_at_wallclock)
            assert (at.hour, at.minute, at.second) == (9, 2, 0)
        finally:
            tg.cancel_scope.cancel()
            loop_scheduler.uninstall()


@pytest.mark.parametrize(
    ("awake_s", "wall_s", "next_in_s"),
    [
        # An hour's sleep during a five-second job: nothing to catch up.
        (5, 3605, 55),
        # Awake long enough to miss a minute as well: one run at once.
        (70, 3670, 0),
        # The clock was set forward or back a little meanwhile.
        (5, 7, 53),
        (5, 4, 56),
    ],
)
async def test_1951_time_asleep_during_the_job_is_not_caught_up(
    monkeypatch, awake_s: int, wall_s: int, next_in_s: int
):
    from types import SimpleNamespace

    clock = {
        "wall": datetime.datetime(2026, 6, 1, 9, 0).timestamp(),
        "monotonic": 1000.0,
    }
    monkeypatch.setattr(
        loop_scheduler,
        "time",
        SimpleNamespace(
            time=lambda: clock["wall"], monotonic=lambda: clock["monotonic"]
        ),
    )

    async def run_job(*_args, **_kwargs):
        clock["wall"] += wall_s
        clock["monotonic"] += awake_s

    async with anyio.create_task_group() as tg:
        loop_scheduler.install(tg, run_job, FakeTransport(), 1)
        try:
            token = _register_simple_cron(cron_expression="* * * * *")
            entry = loop_scheduler._PENDING_BY_TOKEN[token]
            await loop_scheduler._fire(token)
            assert entry.iteration_count == 1
            assert entry.fire_at_wallclock - clock["wall"] == next_in_s
        finally:
            tg.cancel_scope.cancel()
            loop_scheduler.uninstall()


async def test_1951_busy_chat_still_skips_the_run(monkeypatch):
    """Another run in the chat, not the loop's own job: no catch-up."""
    async with anyio.create_task_group() as tg:
        recorder = RunJobRecorder()
        loop_scheduler.install(
            tg, recorder, FakeTransport(), 1, is_chat_busy=lambda _chat: True
        )
        try:
            token = _register_simple_cron(cron_expression="* * * * *")
            entry = loop_scheduler._PENDING_BY_TOKEN[token]
            entry.fire_at_wallclock = time.time() - 600
            await loop_scheduler._fire(token)
            assert recorder.calls == []
            assert entry.fire_at_wallclock > time.time()
        finally:
            tg.cancel_scope.cancel()
            loop_scheduler.uninstall()
