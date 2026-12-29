"""Tests for the /at delayed-run command and at_scheduler (#288, #362)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
import pytest

from untether.commands import CommandContext
from untether.config import ProjectConfig, ProjectsConfig
from untether.context import RunContext
from untether.router import AutoRouter, RunnerEntry
from untether.runners.mock import ScriptRunner
from untether.telegram import at_scheduler
from untether.telegram.commands.at import AtCommand, _format_delay, _parse_args
from untether.transport import MessageRef
from untether.transport_runtime import ResolvedMessage, TransportRuntime

pytestmark = pytest.mark.anyio


# ── Parse tests ─────────────────────────────────────────────────────────


class TestParse:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("60s test", (60, "test")),
            ("2m hello world", (120, "hello world")),
            ("1h do a thing", (3600, "do a thing")),
            ("30m multi\nline\nprompt", (1800, "multi\nline\nprompt")),
            ("   5m   extra space   ", (300, "extra space")),
            ("90s single seconds", (90, "single seconds")),
            ("24h max", (86400, "max")),
        ],
    )
    def test_parse_valid(self, text, expected):
        assert _parse_args(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "30m",  # no prompt
            "30m   ",  # whitespace-only prompt
            "1d hello",  # days unit not supported
            "x10s hello",  # letter before number
            "59s hello",  # below minimum
            "25h hello",  # above maximum (86400s = 24h, 25h = 90000s)
            "0s hello",  # zero
            "hello world",  # no duration
            "10 hello",  # missing unit
        ],
    )
    def test_parse_invalid(self, text):
        assert _parse_args(text) is None

    def test_parse_unit_case_insensitive(self):
        assert _parse_args("30M hello") == (1800, "hello")
        assert _parse_args("2H go") == (7200, "go")


# ── _format_delay tests ──────────────────────────────────────────────────


class TestFormatDelay:
    @pytest.mark.parametrize(
        "delay_s,expected",
        [
            (30, "30s"),
            (60, "1m"),
            (90, "1m 30s"),
            (600, "10m"),
            (3600, "1h"),
            (3660, "1h 1m"),
            (5400, "1h 30m"),
        ],
    )
    def test_format(self, delay_s, expected):
        assert _format_delay(delay_s) == expected


# ── Scheduler fakes ──────────────────────────────────────────────────────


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
    def __init__(self):
        self.calls: list[tuple] = []

    async def __call__(self, *args, **kwargs):
        self.calls.append(args)


# ── Fake TransportRuntime for /at engine resolution (#362) ──────────────


class _FakeRuntime:
    """Minimal stand-in for TransportRuntime exposing the two methods
    AtCommand.handle calls: resolve_message (no directives; see
    ``test_1811_directives`` for those) + resolve_engine.
    """

    def __init__(
        self,
        *,
        chat_to_context: dict[int, RunContext] | None = None,
        engine_for_context: dict[str | None, str] | None = None,
        global_default: str = "codex",
    ):
        self._chat_to_context = chat_to_context or {}
        self._engine_for_context = engine_for_context or {}
        self._global_default = global_default

    def resolve_message(self, *, text, reply_text, ambient_context, chat_id):
        return ResolvedMessage(
            prompt=text,
            resume_token=None,
            engine_override=None,
            context=ambient_context or self._chat_to_context.get(chat_id),
        )

    def resolve_engine(self, *, engine_override, context):
        if engine_override is not None:
            return engine_override
        if context is None or context.project is None:
            return self._global_default
        return self._engine_for_context.get(context.project, self._global_default)


# ── AtCommand.handle tests ──────────────────────────────────────────────


def _make_ctx(
    args_text: str,
    chat_id: int = 12345,
    *,
    runtime: Any = None,
    thread_id: int | None = None,
    **extra: Any,
) -> CommandContext:
    message = MessageRef(channel_id=chat_id, message_id=1, thread_id=thread_id)
    return CommandContext(
        command="at",
        text=f"/at {args_text}",
        args_text=args_text,
        args=tuple(args_text.split()),
        message=message,
        reply_to=None,
        reply_text=None,
        config_path=None,
        plugin_config={},
        runtime=runtime if runtime is not None else _FakeRuntime(),
        executor=None,  # type: ignore[arg-type]
        **extra,
    )


def _runtime_1811(tmp_path: Path) -> TransportRuntime:
    """Chat 12345 is bound to ``mine`` (Claude); ``other`` defaults to Codex."""
    router = AutoRouter(
        entries=[
            RunnerEntry(engine=engine, runner=ScriptRunner([], engine=engine))
            for engine in ("claude", "codex", "pi")
        ],
        default_engine="pi",
    )
    projects = {
        key: ProjectConfig(
            alias=key,
            path=tmp_path,
            worktrees_dir=Path(".worktrees"),
            default_engine=engine,
        )
        for key, engine in (("mine", "claude"), ("other", "codex"))
    }
    return TransportRuntime(
        router=router,
        projects=ProjectsConfig(projects=projects, chat_map={12345: "mine"}),
    )


class TestAtCommand:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        """Each test starts with a clean scheduler state."""
        at_scheduler.uninstall()
        yield
        at_scheduler.uninstall()

    async def test_usage_when_empty(self):
        result = await AtCommand().handle(_make_ctx(""))
        assert result is not None
        assert "Usage: /at" in result.text

    async def test_scheduler_not_installed(self):
        result = await AtCommand().handle(_make_ctx("60s test"))
        assert result is not None
        assert "not installed" in result.text

    async def test_invalid_format_reply(self):
        # Install so parsing actually runs all the way through.
        async with anyio.create_task_group() as tg:
            at_scheduler.install(tg, _fake_run_job, FakeTransport(), 999)
            try:
                result = await AtCommand().handle(_make_ctx("xyz prompt"))
                assert result is not None
                assert "\u274c" in result.text
                assert "Usage" in result.text
            finally:
                tg.cancel_scope.cancel()

    async def test_schedule_successful(self):
        run_recorder = RunJobRecorder()
        transport = FakeTransport()
        async with anyio.create_task_group() as tg:
            at_scheduler.install(tg, run_recorder, transport, 12345)
            try:
                result = await AtCommand().handle(_make_ctx("60s test prompt"))
                assert result is not None
                assert "Scheduled" in result.text
                assert "1m" in result.text
                assert "Cancel with /cancel" in result.text
                # One pending delay should be tracked.
                pending = at_scheduler.pending_for_chat(12345)
                assert len(pending) == 1
                assert pending[0].prompt == "test prompt"
            finally:
                tg.cancel_scope.cancel()

    async def test_handle_captures_project_engine_for_mapped_chat(self):
        """#362 — /at on a project-bound chat captures project + engine."""
        runtime = _FakeRuntime(
            chat_to_context={12345: RunContext(project="acme", branch=None)},
            engine_for_context={"acme": "pi"},
            global_default="codex",
        )
        run_recorder = RunJobRecorder()
        transport = FakeTransport()
        async with anyio.create_task_group() as tg:
            at_scheduler.install(tg, run_recorder, transport, 12345)
            try:
                result = await AtCommand().handle(
                    _make_ctx("60s do something", runtime=runtime)
                )
                assert result is not None
                assert "Scheduled" in result.text
                pending = at_scheduler.pending_for_chat(12345)
                assert len(pending) == 1
                assert pending[0].context is not None
                assert pending[0].context.project == "acme"
                assert pending[0].engine_override == "pi"
            finally:
                tg.cancel_scope.cancel()

    async def test_handle_captures_global_default_when_unmapped(self):
        """#362 — /at on an unmapped chat captures the global default engine."""
        runtime = _FakeRuntime(global_default="codex")  # no project mapping
        run_recorder = RunJobRecorder()
        transport = FakeTransport()
        async with anyio.create_task_group() as tg:
            at_scheduler.install(tg, run_recorder, transport, 99999)
            try:
                result = await AtCommand().handle(
                    _make_ctx("60s probe", chat_id=99999, runtime=runtime)
                )
                assert result is not None
                pending = at_scheduler.pending_for_chat(99999)
                assert len(pending) == 1
                # #271 follow-up: even unmapped chats now get a fresh
                # RunContext carrying just the trigger_source so the footer
                # renders `⏰ at:<token>`.
                assert pending[0].context is not None
                assert pending[0].context.project is None
                assert pending[0].context.trigger_source is not None
                assert pending[0].context.trigger_source.startswith("at:")
                assert pending[0].context.trigger_source == f"at:{pending[0].token}"
                # Resolved engine is captured even when project is None so a
                # later config change to the global default can't drift the
                # frozen run (mirrors cron.engine).
                assert pending[0].engine_override == "codex"
            finally:
                tg.cancel_scope.cancel()

    async def test_handle_stamps_trigger_source_on_mapped_chat(self):
        """#271 follow-up: /at preserves the project mapping AND stamps
        trigger_source = 'at:<token>' so the run footer shows ⏰ at:<id>."""
        runtime = _FakeRuntime(
            chat_to_context={12345: RunContext(project="acme", branch=None)},
            engine_for_context={"acme": "pi"},
            global_default="codex",
        )
        run_recorder = RunJobRecorder()
        transport = FakeTransport()
        async with anyio.create_task_group() as tg:
            at_scheduler.install(tg, run_recorder, transport, 12345)
            try:
                await AtCommand().handle(_make_ctx("60s do something", runtime=runtime))
                pending = at_scheduler.pending_for_chat(12345)
                assert len(pending) == 1
                # Project mapping preserved (#362) AND trigger_source stamped.
                assert pending[0].context is not None
                assert pending[0].context.project == "acme"
                assert pending[0].context.trigger_source == f"at:{pending[0].token}"
            finally:
                tg.cancel_scope.cancel()

    async def test_handle_uses_chat_agent_default_over_project(self):
        """#950 — the chat's /agent default (or a topic default) beats the
        project and global defaults, as it does for a plain prompt."""
        runtime = _FakeRuntime(
            chat_to_context={12345: RunContext(project="acme", branch=None)},
            engine_for_context={"acme": "pi"},
            global_default="codex",
        )
        async with anyio.create_task_group() as tg:
            at_scheduler.install(tg, RunJobRecorder(), FakeTransport(), 12345)
            try:
                await AtCommand().handle(
                    _make_ctx(
                        "60s probe",
                        runtime=runtime,
                        thread_id=10,
                        default_engine_override="opencode",
                    )
                )
                pending = at_scheduler.pending_for_chat(12345)
                assert len(pending) == 1
                assert pending[0].engine_override == "opencode"
                assert pending[0].thread_id == 10
                assert pending[0].context is not None
                assert pending[0].context.project == "acme"
            finally:
                tg.cancel_scope.cancel()

    async def test_handle_uses_ambient_context_for_project_default(self):
        """#950 — a topic/chat bound with /ctx resolves its project (and that
        project's engine) like a plain prompt there, not the chat's mapping."""
        runtime = _FakeRuntime(
            chat_to_context={12345: RunContext(project="acme", branch=None)},
            engine_for_context={"acme": "pi", "beta": "claude"},
            global_default="codex",
        )
        async with anyio.create_task_group() as tg:
            at_scheduler.install(tg, RunJobRecorder(), FakeTransport(), 12345)
            try:
                await AtCommand().handle(
                    _make_ctx(
                        "60s probe",
                        runtime=runtime,
                        ambient_context=RunContext(project="beta", branch="feat"),
                    )
                )
                pending = at_scheduler.pending_for_chat(12345)
                assert len(pending) == 1
                assert pending[0].engine_override == "claude"
                assert pending[0].context is not None
                assert pending[0].context.project == "beta"
                assert pending[0].context.branch == "feat"
            finally:
                tg.cancel_scope.cancel()

    @pytest.mark.parametrize(
        ("args", "project", "branch", "engine", "prompt"),
        [
            ("60s /other run pwd", "other", None, "codex", "run pwd"),
            ("60s /pi /other @dev/x go", "other", "dev/x", "pi", "go"),
            ("60s @dev/x go", "mine", "dev/x", "claude", "go"),
            ("60s /nosuch go", "mine", None, "claude", "/nosuch go"),
            ("60s go /other", "mine", None, "claude", "go /other"),
        ],
    )
    async def test_1811_directives(
        self, tmp_path, args, project, branch, engine, prompt
    ):
        """`/at 60s /<project> …` ran in the chat's own project, with the
        directive left in the prompt."""
        async with anyio.create_task_group() as tg:
            at_scheduler.install(tg, RunJobRecorder(), FakeTransport(), 12345)
            try:
                result = await AtCommand().handle(
                    _make_ctx(args, runtime=_runtime_1811(tmp_path))
                )
                assert "Scheduled" in result.text
                (pending,) = at_scheduler.pending_for_chat(12345)
                assert pending.prompt == prompt
                assert pending.engine_override == engine
                assert (pending.context.project, pending.context.branch) == (
                    project,
                    branch,
                )
            finally:
                tg.cancel_scope.cancel()

    @pytest.mark.parametrize(
        ("args", "text"),
        [
            ("60s /pi /codex go", "multiple engine directives"),
            ("60s /other", "add a prompt after the directive"),
        ],
    )
    async def test_1811_bad_directive_schedules_nothing(self, tmp_path, args, text):
        async with anyio.create_task_group() as tg:
            at_scheduler.install(tg, RunJobRecorder(), FakeTransport(), 12345)
            try:
                result = await AtCommand().handle(
                    _make_ctx(args, runtime=_runtime_1811(tmp_path))
                )
                assert text in result.text
                assert at_scheduler.pending_for_chat(12345) == []
            finally:
                tg.cancel_scope.cancel()


# ── Scheduler: schedule / cancel / drain ────────────────────────────────


class TestAtScheduler:
    @pytest.fixture(autouse=True)
    def _cleanup(self):
        at_scheduler.uninstall()
        yield
        at_scheduler.uninstall()

    async def test_schedule_rejects_below_min(self):
        async with anyio.create_task_group() as tg:
            at_scheduler.install(tg, _fake_run_job, FakeTransport(), 1)
            try:
                with pytest.raises(at_scheduler.AtSchedulerError):
                    at_scheduler.schedule_delayed_run(1, None, 30, "x")
            finally:
                tg.cancel_scope.cancel()

    async def test_schedule_rejects_above_max(self):
        async with anyio.create_task_group() as tg:
            at_scheduler.install(tg, _fake_run_job, FakeTransport(), 1)
            try:
                with pytest.raises(at_scheduler.AtSchedulerError):
                    at_scheduler.schedule_delayed_run(
                        1, None, at_scheduler.MAX_DELAY_SECONDS + 1, "x"
                    )
            finally:
                tg.cancel_scope.cancel()

    async def test_schedule_respects_per_chat_cap(self):
        async with anyio.create_task_group() as tg:
            at_scheduler.install(tg, _fake_run_job, FakeTransport(), 1)
            try:
                for _ in range(at_scheduler.PER_CHAT_LIMIT):
                    at_scheduler.schedule_delayed_run(1, None, 60, "x")
                with pytest.raises(at_scheduler.AtSchedulerError):
                    at_scheduler.schedule_delayed_run(1, None, 60, "over cap")
            finally:
                tg.cancel_scope.cancel()

    async def test_cancel_pending_for_chat(self):
        async with anyio.create_task_group() as tg:
            at_scheduler.install(tg, _fake_run_job, FakeTransport(), 1)
            try:
                at_scheduler.schedule_delayed_run(111, None, 60, "a")
                at_scheduler.schedule_delayed_run(111, None, 60, "b")
                at_scheduler.schedule_delayed_run(222, None, 60, "c")
                assert at_scheduler.active_count() == 3
                cancelled = at_scheduler.cancel_pending_for_chat(111)
                assert cancelled == 2
                assert at_scheduler.active_count() == 1
                assert at_scheduler.pending_for_chat(222)[0].prompt == "c"
            finally:
                tg.cancel_scope.cancel()

    async def test_826_cancel_pending_for_chat_thread_filter(self):
        """#826: a thread filter cancels only that topic's /at delays."""
        async with anyio.create_task_group() as tg:
            at_scheduler.install(tg, _fake_run_job, FakeTransport(), 1)
            try:
                at_scheduler.schedule_delayed_run(333, 6, 60, "topic-6")
                at_scheduler.schedule_delayed_run(333, 10, 60, "topic-10")
                at_scheduler.schedule_delayed_run(333, None, 60, "general")
                cancelled = at_scheduler.cancel_pending_for_chat(
                    333, thread_filter=lambda t: t == 10
                )
                assert cancelled == 1
                prompts = {p.prompt for p in at_scheduler.pending_for_chat(333)}
                assert prompts == {"topic-6", "general"}
                # Default (no filter) still drops the whole chat.
                assert at_scheduler.cancel_pending_for_chat(333) == 2
            finally:
                tg.cancel_scope.cancel()

    async def test_uninstall_clears_pending(self):
        async with anyio.create_task_group() as tg:
            at_scheduler.install(tg, _fake_run_job, FakeTransport(), 1)
            at_scheduler.schedule_delayed_run(1, None, 60, "x")
            assert at_scheduler.active_count() == 1
            tg.cancel_scope.cancel()
        at_scheduler.uninstall()
        assert at_scheduler.active_count() == 0

    async def test_run_delayed_forwards_captured_context_and_engine(self):
        """#362 — _run_delayed passes the frozen context+engine to run_job."""
        recorder = RunJobRecorder()
        transport = FakeTransport()
        captured_context = RunContext(project="pi-test", branch=None)

        # Patch MIN_DELAY_SECONDS to allow a 1s schedule for fast firing.
        original_min = at_scheduler.MIN_DELAY_SECONDS
        at_scheduler.MIN_DELAY_SECONDS = 1
        try:
            async with anyio.create_task_group() as tg:
                at_scheduler.install(tg, recorder, transport, 555)
                at_scheduler.schedule_delayed_run(
                    555,
                    10,
                    1,
                    "go",
                    context=captured_context,
                    engine_override="pi",
                )
                # Wait for fire (1s sleep + a small buffer).
                await anyio.sleep(2.0)
                tg.cancel_scope.cancel()
        finally:
            at_scheduler.MIN_DELAY_SECONDS = original_min

        assert len(recorder.calls) == 1
        args = recorder.calls[0]
        # _RUN_JOB positional layout per at_scheduler._run_delayed:
        #   (chat_id, message_id, prompt, resume_token, context, thread_id,
        #    chat_session_key, reply_ref, on_thread_known, engine_override,
        #    progress_ref)
        assert args[0] == 555
        assert args[2] == "go"
        # #362 captured project preserved; #271 follow-up stamps trigger_source.
        assert args[4] is not None
        assert args[4].project == captured_context.project
        assert args[4].trigger_source is not None
        assert args[4].trigger_source.startswith("at:")
        assert args[9] == "pi"  # engine_override (was None pre-#362)
        # #1920: the notice is posted in the topic, as the run is.
        assert args[5] == 10
        assert transport.sent[0][2].thread_id == 10


async def _fake_run_job(*args, **kwargs):
    """Drop-in replacement for run_job — does nothing."""
    return
