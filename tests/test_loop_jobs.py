"""Loop mode's own runs through the real main loop: the folder they work in
(#1909, #941) and what stops them (#1934, #1929)."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import anyio
import pytest
import structlog

import untether.telegram.loop as telegram_loop
from tests.telegram_fakes import FakeBot, FakeTransport, _make_router
from untether import loop_scheduler
from untether.config import ProjectConfig, ProjectsConfig
from untether.context import RunContext
from untether.markdown import MarkdownPresenter
from untether.model import CompletedEvent, ResumeToken, StartedEvent, UntetherEvent
from untether.runner_bridge import ExecBridgeConfig
from untether.runners import claude as claude_runner
from untether.runners.mock import MockRunner
from untether.runners.run_options import EngineRunOptions, apply_run_options
from untether.settings import TelegramTopicsSettings
from untether.telegram.bridge import TelegramBridgeConfig
from untether.telegram.topic_state import TopicStateStore, resolve_state_path
from untether.telegram.types import TelegramIncomingMessage
from untether.transport_runtime import TransportRuntime
from untether.utils.paths import get_run_base_dir, get_run_thread_id

pytestmark = pytest.mark.anyio

CHAT = 123
SESSION = "conv-1"


@pytest.fixture(autouse=True)
def _clean_scheduler():
    loop_scheduler.uninstall()
    yield
    loop_scheduler.uninstall()


class LoopRunner(MockRunner):
    """Its first run asks for a schedule, as Claude's hook or stream does;
    ``hold`` keeps every loop job working until it is cancelled."""

    def __init__(self, tool: str | None = None, *, hold: bool = False) -> None:
        super().__init__(engine="claude")
        self.tool = tool
        self.hold = hold
        self.jobs: list[tuple[str, Path | None, int | None, dict[str, Any]]] = []

    async def run(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        token = ResumeToken(engine=self.engine, value=SESSION)
        yield StartedEvent(engine=self.engine, resume=token, title="t")
        if "Loop iteration" in prompt:
            self.jobs.append(
                (
                    prompt,
                    get_run_base_dir(),
                    get_run_thread_id(),
                    structlog.contextvars.get_contextvars(),
                )
            )
            if self.hold:
                await anyio.sleep_forever()
        elif self.tool is not None:
            state = claude_runner.ClaudeStreamState()
            state.factory._resume = token
            content = claude_runner.claude_schema.StreamToolUseBlock(
                id="toolu_1",
                name=self.tool,
                input={
                    "cron": "* * * * *",
                    "delaySeconds": 900,
                    "prompt": "tick",
                },
            )
            with apply_run_options(EngineRunOptions(loop_enabled=True)):
                claude_runner._observe_loop_tool_use(state, content)
        yield CompletedEvent(engine=self.engine, resume=token, ok=True, answer="ok")


def _msg(text: str, message_id: int, **kw: Any) -> TelegramIncomingMessage:
    return TelegramIncomingMessage(
        transport="telegram",
        chat_id=CHAT,
        message_id=message_id,
        text=text,
        reply_to_message_id=kw.pop("reply_to_message_id", None),
        reply_to_text=None,
        sender_id=CHAT,
        **{"chat_type": "private", **kw},
    )


async def _until(predicate: Callable[[], Any]) -> None:
    with anyio.fail_after(5):
        while not predicate():
            await anyio.sleep(0.01)


def _texts(transport: FakeTransport) -> list[str]:
    return [c["message"].text for c in transport.send_calls + transport.edit_calls]


def _projects(tmp_path: Path, default: str | None) -> ProjectsConfig:
    projects = {}
    for name in ("alpha", "beta"):
        (tmp_path / name).mkdir(exist_ok=True)
        projects[name] = ProjectConfig(name, tmp_path / name, Path(".worktrees"))
    return ProjectsConfig(projects, default)


def _cfg(
    tmp_path: Path,
    runner: MockRunner,
    transport: FakeTransport,
    *,
    default: str | None = "alpha",
) -> TelegramBridgeConfig:
    return TelegramBridgeConfig(
        bot=FakeBot(),
        runtime=TransportRuntime(
            router=_make_router(runner),
            projects=_projects(tmp_path, default),
            config_path=tmp_path / "untether.toml",
        ),
        chat_id=CHAT,
        startup_msg="",
        exec_cfg=ExecBridgeConfig(
            transport=transport, presenter=MarkdownPresenter(), final_notify=True
        ),
        forward_coalesce_s=0.0,
        media_group_debounce_s=0.0,
    )


def _fire_now() -> None:
    """Every pending loop is due: start its next job."""
    assert loop_scheduler._TASK_GROUP is not None
    for token in list(loop_scheduler._PENDING_BY_TOKEN):
        loop_scheduler._TASK_GROUP.start_soon(loop_scheduler._fire, token)


def _saved_entry(**changes: Any) -> dict[str, Any]:
    """An entry as 0.36.3rc12 and older wrote it: never with a project."""
    now = time.time()
    return {
        "token": "ut_loop_00000001",
        "upstream_cron_id": None,
        "tool_use_id": "toolu_old",
        "chat_id": CHAT,
        "thread_id": None,
        "kind": "wakeup",
        "cron_expression": None,
        "delay_seconds": 900.0,
        "recurring": False,
        "prompt": "tick",
        "fallback_first_user_message": None,
        "fire_at_wallclock": now - 1,
        "iteration_count": 0,
        "max_iterations": 20,
        "max_total_duration_hours": 4,
        "created_at_wallclock": now - 900,
        "expires_at_wallclock": now + 86_400,
        "context_project": None,
        "context_branch": None,
        "context_permission_mode": None,
        "engine_override": None,
        "resume_token": SESSION,
        "cancelled": False,
        **changes,
    }


def _save(tmp_path: Path, *entries: dict[str, Any]) -> Path:
    path = tmp_path / loop_scheduler.STATE_FILENAME
    path.write_text(json.dumps({"schema_version": 1, "entries": list(entries)}))
    return path


# ---------------------------------------------------------------------------
# #1909: the job works where the message that set it up did
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tool", ["CronCreate", "ScheduleWakeup"])
@pytest.mark.parametrize("restart", [False, True])
async def test_1909_a_job_works_in_the_project_that_set_it_up(
    tmp_path: Path, tool: str, restart: bool
) -> None:
    """``/beta`` in a chat whose own project is alpha."""
    runner = LoopRunner(tool)
    transport = FakeTransport()

    async def set_up(_cfg: TelegramBridgeConfig):
        yield _msg("/beta tick every minute", 10)
        await _until(lambda: loop_scheduler.active_count())
        await _until(lambda: any("ok" in t for t in _texts(transport)))
        await anyio.sleep(0.1)  # the run is over: the chat isn't busy
        if not restart:
            _fire_now()
            await _until(lambda: runner.jobs)

    async def restarted(_cfg: TelegramBridgeConfig):
        await _until(lambda: loop_scheduler.active_count())
        _fire_now()
        await _until(lambda: runner.jobs)
        yield _msg("bye", 11)

    await telegram_loop.run_main_loop(_cfg(tmp_path, runner, transport), set_up)
    if restart:
        loop_scheduler.uninstall()
        await telegram_loop.run_main_loop(_cfg(tmp_path, runner, transport), restarted)

    ((_, folder, _, logged),) = runner.jobs
    assert folder == tmp_path / "beta"
    assert logged["cwd"] == str(tmp_path / "beta")
    assert logged["project"] == "beta"
    assert any("dir: beta" in text for text in _texts(transport))


async def test_1909_only_the_project_and_branch_go_along(tmp_path: Path) -> None:
    """Not a plan's approval or a one-off mode of the run that scheduled it."""
    from untether.utils.paths import (
        reset_run_channel_id,
        reset_run_context,
        set_run_channel_id,
        set_run_context,
    )

    async def run_job(*_args: Any, **_kw: Any) -> None: ...

    chat = set_run_channel_id(CHAT)
    context = set_run_context(
        RunContext(
            project="alpha",
            branch="feat",
            trigger_source="at:1",
            permission_mode="plan",
            approved_plan="p1",
        )
    )
    state = claude_runner.ClaudeStreamState()
    try:
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, run_job, FakeTransport(), 1)
            token, error = claude_runner._register_cron_from_input(
                state, "t1", {"cron": "* * * * *", "prompt": "x"}, session_id=SESSION
            )
            tg.cancel_scope.cancel()
    finally:
        reset_run_context(context)
        reset_run_channel_id(chat)
    assert error is None and token is not None
    (entry,) = loop_scheduler.pending_for_chat(CHAT)
    assert entry.context == RunContext(
        project="alpha", branch="feat", trigger_source=f"loop:{token}"
    )


@pytest.mark.parametrize("topic", [None, 7])
async def test_1909_a_job_saved_without_a_project_gets_the_chats_or_topics_own(
    tmp_path: Path, topic: int | None
) -> None:
    runner = LoopRunner()
    transport = FakeTransport()
    cfg = _cfg(tmp_path, runner, transport)
    if topic is not None:
        cfg.topics = TelegramTopicsSettings(enabled=True, scope="main")
        store = TopicStateStore(resolve_state_path(tmp_path / "untether.toml"))
        await store.set_context(CHAT, topic, RunContext(project="beta"))
    path = _save(tmp_path, _saved_entry(thread_id=topic))

    async def poller(_cfg: TelegramBridgeConfig):
        await _until(lambda: runner.jobs)
        yield _msg("bye", 11)

    await telegram_loop.run_main_loop(cfg, poller)
    ((_, folder, thread, _),) = runner.jobs
    assert folder == tmp_path / ("alpha" if topic is None else "beta")
    assert thread == topic
    assert json.loads(path.read_text())["entries"] == []  # a one-off: done


@pytest.mark.parametrize("fails", [False, True])
async def test_1909_a_job_with_no_project_to_find_is_dropped_with_a_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    runner = LoopRunner()
    transport = FakeTransport()
    cfg = _cfg(tmp_path, runner, transport, default="alpha" if fails else None)
    if fails:

        def boom(*_a: Any, **_kw: Any) -> None:
            raise OSError("unreadable")

        monkeypatch.setattr(telegram_loop, "_merge_topic_context", boom)
    path = _save(tmp_path, _saved_entry(kind="cron", cron_expression="* * * * *"))

    async def poller(_cfg: TelegramBridgeConfig):
        await _until(lambda: transport.send_calls)
        await anyio.sleep(0.1)
        return
        yield

    await telegram_loop.run_main_loop(cfg, poller)
    assert runner.jobs == []
    assert _texts(transport) == [
        "⏰ Scheduled run cancelled — it was saved by an earlier version without "
        "its project. Ask again to reschedule it."
    ]
    assert json.loads(path.read_text())["entries"] == []


async def test_1909_a_chat_without_any_project_keeps_its_loops(tmp_path: Path) -> None:
    """The run that set it up had no project either, and the job says so: the
    same folder, also after a restart."""

    async def run_job(*args: Any, **_kw: Any) -> None:
        jobs.append(args)

    jobs: list[Any] = []
    path = tmp_path / loop_scheduler.STATE_FILENAME
    for _ in range(2):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, run_job, FakeTransport(), 1, state_path=path)
            if not jobs and not loop_scheduler.active_count():
                loop_scheduler.register_pending_cron(
                    session_id=SESSION,
                    tool_use_id="t",
                    cron_expression="* * * * *",
                    prompt="x",
                    recurring=True,
                    chat_id=CHAT,
                )
            await anyio.wait_all_tasks_blocked()
            assert loop_scheduler.active_count() == 1
            _fire_now()
            await _until(lambda: jobs)
            tg.cancel_scope.cancel()
        loop_scheduler.uninstall()


async def test_1909_the_log_context_of_the_run_that_set_it_up_ends_with_it() -> None:
    """Its ``cwd`` was logged for jobs that ran somewhere else."""
    logged: list[dict[str, Any]] = []

    async def run_job(*_args: Any, **_kw: Any) -> None:
        logged.append(structlog.contextvars.get_contextvars())

    async with anyio.create_task_group() as tg:
        loop_scheduler.install(tg, run_job, FakeTransport(), 1)
        with structlog.contextvars.bound_contextvars(cwd="/there", run_id="r1"):
            loop_scheduler.register_pending_wakeup(
                session_id=SESSION,
                tool_use_id="t",
                delay_seconds=0.01,
                prompt="x",
                chat_id=CHAT,
            )
        await _until(lambda: logged)
        tg.cancel_scope.cancel()
    assert logged == [{}]
