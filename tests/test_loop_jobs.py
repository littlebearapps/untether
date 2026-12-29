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
from untether.settings import TelegramFilesSettings, TelegramTopicsSettings
from untether.telegram.api_models import File
from untether.telegram.bridge import CANCEL_CALLBACK_DATA, TelegramBridgeConfig
from untether.telegram.topic_state import TopicStateStore, resolve_state_path
from untether.telegram.types import (
    TelegramCallbackQuery,
    TelegramDocument,
    TelegramIncomingMessage,
    TelegramVoice,
)
from untether.transport import MessageRef
from untether.transport_runtime import TransportRuntime
from untether.utils.paths import get_run_base_dir, get_run_thread_id

pytestmark = pytest.mark.anyio

CHAT = 123
SESSION = "conv-1"
# Due only when a test says so (``_fire_now``, or a restored entry's own time).
RARELY = "0 0 1 6 *"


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
                    "cron": RARELY,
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
                state, "t1", {"cron": RARELY, "prompt": "x"}, session_id=SESSION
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
    path = _save(tmp_path, _saved_entry(kind="cron", cron_expression=RARELY))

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
    for runs in (1, 2):
        async with anyio.create_task_group() as tg:
            loop_scheduler.install(tg, run_job, FakeTransport(), 1, state_path=path)
            if not jobs and not loop_scheduler.active_count():
                loop_scheduler.register_pending_cron(
                    session_id=SESSION,
                    tool_use_id="t",
                    cron_expression=RARELY,
                    prompt="x",
                    recurring=True,
                    chat_id=CHAT,
                )
            await anyio.wait_all_tasks_blocked()
            assert loop_scheduler.active_count() == 1
            _fire_now()
            await _until(lambda runs=runs: len(jobs) == runs)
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


# ---------------------------------------------------------------------------
# #1934: /cancel while a loop's job works
# ---------------------------------------------------------------------------

LOOP_STOPPED = "❌ cancelled 1 active loop."
GOES_ON = (
    "The loop goes on. To stop it, send /cancel (not as a reply) when no other "
    "run is working or waiting here."
)


async def _during_a_job(
    tmp_path: Path,
    update: Callable[[MessageRef], Any],
    *,
    recurring: bool = True,
    entry: dict[str, Any] | None = None,
    others: tuple[dict[str, Any], ...] = (),
) -> tuple[FakeTransport, set[str]]:
    """Send ``update(card)`` while the loop's first job works; what was said
    and the loops left."""
    runner = LoopRunner(hold=True)
    transport = FakeTransport()
    job = _saved_entry(
        kind="cron",
        cron_expression=RARELY,
        recurring=recurring,
        context_project="alpha",
        **(entry or {}),
    )
    _save(tmp_path, job, *others)
    left: set[str] = set()

    async def poller(_cfg: TelegramBridgeConfig):
        await _until(lambda: runner.jobs)
        card = next(
            c["ref"]
            for c in transport.send_calls
            if "claude" in c["message"].text and "/loop" not in c["message"].text
        )
        updates = update(card)
        for item in updates if isinstance(updates, list) else [updates]:
            yield item
        await _until(lambda: any("cancelled` ·" in t for t in _texts(transport)))
        await anyio.sleep(0.3)
        left.update(loop_scheduler._PENDING_BY_TOKEN)

    await telegram_loop.run_main_loop(_cfg(tmp_path, runner, transport), poller)
    assert len(runner.jobs) == 1
    return transport, left


def _tap(card: MessageRef) -> TelegramCallbackQuery:
    return TelegramCallbackQuery(
        transport="telegram",
        chat_id=CHAT,
        message_id=int(card.message_id),
        callback_query_id="q1",
        data=CANCEL_CALLBACK_DATA,
        sender_id=CHAT,
    )


async def test_1934_a_typed_cancel_during_a_job_stops_the_loop(tmp_path: Path) -> None:
    transport, left = await _during_a_job(tmp_path, lambda _card: _msg("/cancel", 20))
    assert left == set()
    assert _texts(transport).count(LOOP_STOPPED) == 1


async def test_1934_also_when_the_job_is_being_stopped_already(tmp_path: Path) -> None:
    transport, left = await _during_a_job(
        tmp_path, lambda card: [_tap(card), _msg("/cancel", 20)]
    )
    assert left == set()
    assert LOOP_STOPPED in _texts(transport)
    assert "already stopping it." not in _texts(transport)


async def test_1934_only_the_topics_own_loops(tmp_path: Path) -> None:
    topic = {"thread_id": 7}
    other = _saved_entry(
        token="ut_loop_other",
        tool_use_id="t2",
        thread_id=8,
        fire_at_wallclock=time.time() + 600,
        context_project="alpha",
    )
    same = {**other, "token": "ut_loop_same", "tool_use_id": "t3", "thread_id": 7}
    _, left = await _during_a_job(
        tmp_path,
        lambda _card: _msg(
            "/cancel",
            20,
            thread_id=7,
            chat_type="supergroup",
            is_forum=True,
            is_topic_message=True,
        ),
        entry=topic,
        others=(other, same),
    )
    assert left == {"ut_loop_other"}


@pytest.mark.parametrize("how", ["reply", "button"])
async def test_1934_a_cancel_of_one_run_says_that_the_loop_goes_on(
    tmp_path: Path, how: str
) -> None:
    transport, left = await _during_a_job(
        tmp_path,
        lambda card: _tap(card)
        if how == "button"
        else _msg("/cancel", 20, reply_to_message_id=int(card.message_id)),
    )
    assert left == {"ut_loop_00000001"}
    assert _texts(transport).count(GOES_ON) == 1


@pytest.mark.parametrize(("limit", "goes_on"), [(1, False), (2, True)])
async def test_1934_the_last_jobs_loop_does_not_go_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: int, goes_on: bool
) -> None:
    """Counted before the job ends, which can be before Telegram has taken the
    answer to the tap."""

    async def slow_answer(self, *_: Any, **__: Any) -> bool:
        await anyio.sleep(0.2)
        return True

    monkeypatch.setattr(FakeBot, "answer_callback_query", slow_answer)
    transport, _ = await _during_a_job(tmp_path, _tap, entry={"max_iterations": limit})
    assert (GOES_ON in _texts(transport)) is goes_on


@pytest.mark.parametrize("how", ["typed", "button"])
async def test_1934_a_one_off_job_is_just_cancelled(tmp_path: Path, how: str) -> None:
    transport, left = await _during_a_job(
        tmp_path,
        lambda card: _tap(card) if how == "button" else _msg("/cancel", 20),
        recurring=False,
    )
    assert left == set()
    assert not any("loop goes on" in t or "active loop" in t for t in _texts(transport))


@pytest.mark.parametrize(
    ("kind", "stops"), [("cron", False), ("wakeup", True)], ids=["cron", "self_paced"]
)
async def test_1934_a_cancel_of_an_ordinary_run(
    tmp_path: Path, kind: str, stops: bool
) -> None:
    """It leaves the loops Untether runs; a self-paced wake-up belongs to the
    session it stops, and would start that again."""
    runner = LoopRunner(hold=True)
    transport = FakeTransport()
    _save(
        tmp_path,
        _saved_entry(
            kind=kind,
            cron_expression=RARELY if kind == "cron" else None,
            recurring=kind == "cron",
            fire_at_wallclock=time.time() + 600,
            context_project="alpha",
        ),
    )

    async def poller(_cfg: TelegramBridgeConfig):
        yield _msg("Loop iteration (typed)", 10)
        await _until(lambda: runner.jobs)
        yield _msg("/cancel", 20)
        await _until(lambda: any("cancelled` ·" in t for t in _texts(transport)))
        await anyio.sleep(0.1)
        assert loop_scheduler.active_count() == (0 if stops else 1)

    await telegram_loop.run_main_loop(_cfg(tmp_path, runner, transport), poller)
    assert (LOOP_STOPPED in _texts(transport)) is stops


# ---------------------------------------------------------------------------
# #1929: /cancel in the second a job starts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["/cancel", "/new"])
async def test_1929_a_job_stopped_while_the_old_session_closes_never_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    from untether import live_sessions

    closing, closed = anyio.Event(), anyio.Event()

    async def wait_for_handoff(session_id: str, timeout_s: float) -> str:
        closing.set()
        await closed.wait()
        return "exited"

    monkeypatch.setattr(
        live_sessions.live_backend("claude"),
        "wait_for_handoff",
        wait_for_handoff,
        raising=False,
    )
    fire, over = loop_scheduler._fire, anyio.Event()

    async def fired(token: str) -> None:
        await fire(token)
        over.set()

    monkeypatch.setattr(loop_scheduler, "_fire", fired)
    runner = LoopRunner()
    transport = FakeTransport()
    _save(
        tmp_path,
        _saved_entry(
            kind="cron",
            cron_expression=RARELY,
            recurring=True,
            context_project="alpha",
        ),
    )

    async def poller(_cfg: TelegramBridgeConfig):
        await _until(closing.is_set)
        yield _msg(command, 20)
        await _until(lambda: loop_scheduler.active_count() == 0)
        closed.set()
        await _until(over.is_set)
        assert loop_scheduler.active_count() == 0

    await telegram_loop.run_main_loop(_cfg(tmp_path, runner, transport), poller)
    assert runner.jobs == []
    said = _texts(transport)
    assert not any("starting" in t or "sent just before" in t for t in said)
    assert (LOOP_STOPPED in said) is (command == "/cancel")


async def test_1929_a_job_that_ends_its_own_loop_works_on(tmp_path: Path) -> None:
    """Claude's CronDelete stops the jobs after this one."""
    asked: list[bool] = []

    async def run_job(*_args: Any, stopped: Callable[[], bool], **_kw: Any) -> None:
        for reason in ("cron_delete", "user_cancel"):
            entry = next(iter(entries))
            loop_scheduler._PENDING_BY_TOKEN[entry.token] = entry
            entry.cancelled = False
            loop_scheduler.cancel_by_token(entry.token, reason=reason)
            asked.append(stopped())

    entries: list[Any] = []
    async with anyio.create_task_group() as tg:
        loop_scheduler.install(tg, run_job, FakeTransport(), 1)
        loop_scheduler.register_pending_wakeup(
            session_id=SESSION,
            tool_use_id="t",
            delay_seconds=0.01,
            prompt="x",
            chat_id=CHAT,
        )
        entries += loop_scheduler.pending_for_chat(CHAT)
        await _until(lambda: len(asked) == 2)
        tg.cancel_scope.cancel()
    assert asked == [False, True]


@pytest.mark.parametrize("how", ["reply", "button"])
async def test_1934_the_hint_is_true_beside_another_run(
    tmp_path: Path, how: str
) -> None:
    """A /cancel sent then is for that run, which may be another person's; the
    next one stops the loop, as the hint says."""
    runner = LoopRunner(hold=True)
    transport = FakeTransport()
    _save(
        tmp_path,
        _saved_entry(
            kind="cron", cron_expression=RARELY, recurring=True, context_project="alpha"
        ),
    )
    group = {"chat_type": "supergroup"}

    def cancelled() -> int:
        cards = [c for c in transport.edit_calls if "cancelled` ·" in c["message"].text]
        return len({c["ref"] for c in cards})

    async def poller(_cfg: TelegramBridgeConfig):
        await _until(lambda: runner.jobs)
        card = transport.send_calls[1]["ref"]
        yield _msg("Loop iteration (Bob's own run)", 10, **group)
        await _until(lambda: len(runner.jobs) == 2)
        reply = _msg("/cancel", 20, reply_to_message_id=int(card.message_id), **group)
        yield _tap(card) if how == "button" else reply
        await _until(lambda: GOES_ON in _texts(transport))
        await _until(lambda: cancelled() == 1)
        yield _msg("/cancel", 21, **group)
        await _until(lambda: cancelled() == 2)
        await anyio.sleep(0.1)
        assert loop_scheduler.active_count() == 1  # Bob's run is what stopped
        yield _msg("/cancel", 22, **group)
        await _until(lambda: LOOP_STOPPED in _texts(transport))

    await telegram_loop.run_main_loop(_cfg(tmp_path, runner, transport), poller)
    assert loop_scheduler.active_count() == 0


@pytest.mark.parametrize("dropped", ["upload", "voice"])
async def test_1914_the_rest_of_a_cancel_is_the_same_as_for_a_voice_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dropped: str
) -> None:
    """#1894's rule: it drops what its sender has on the way, and also does
    what it does anyway: stop the chat's one working run, whoever started it."""
    downloading = anyio.Event()

    class SlowBot(FakeBot):
        async def get_file(self, file_id: str) -> File:
            downloading.set()
            await anyio.sleep_forever()
            raise AssertionError

    async def transcribe(**_: Any) -> None:
        downloading.set()
        await anyio.sleep_forever()

    monkeypatch.setattr(telegram_loop, "transcribe_voice", transcribe)
    runner = LoopRunner(hold=True)
    transport = FakeTransport()
    cfg = _cfg(tmp_path, runner, transport)
    cfg.bot = SlowBot()
    cfg.files = TelegramFilesSettings(enabled=True, auto_put_mode="prompt")
    _save(
        tmp_path,
        _saved_entry(
            kind="cron", cron_expression=RARELY, recurring=True, context_project="alpha"
        ),
    )
    sent: dict[str, Any] = (
        {"document": TelegramDocument("d", "d.txt", "text/plain", 5, {})}
        if dropped == "upload"
        else {"voice": TelegramVoice("v", None, None, None, {})}
    )

    async def poller(_cfg: TelegramBridgeConfig):
        await _until(lambda: runner.jobs)
        yield _msg("read this" if dropped == "upload" else "", 10, **sent)
        with anyio.fail_after(5):
            await downloading.wait()
        yield _msg("/cancel", 20)
        await _until(lambda: any("cancelled` ·" in t for t in _texts(transport)))
        await anyio.sleep(0.1)

    await telegram_loop.run_main_loop(cfg, poller)
    texts = _texts(transport)
    assert len(runner.jobs) == 1 and loop_scheduler.active_count() == 0
    assert texts.count(LOOP_STOPPED) == 1
    assert sum("Dropped 1 message sent just before /cancel" in t for t in texts) == 1
