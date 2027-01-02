"""#1980, #1981: a Codex goal is paused when the person stops the run, and when
the chat goes to a stricter mode while it works. Codex keeps the goal with the
thread and would otherwise go on with it at the next resume, or turn by turn in
the old mode. App-server against the fake of ``test_codex_app_server_runner``,
exec against the one of ``test_codex_exec_goal``; recorded on codex-cli 0.180.0.
"""

from __future__ import annotations

import os
import signal
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

import untether.runner as runner_module
from tests import test_codex_app_server_runner as _rt
from tests import test_codex_exec_goal as _ex
from tests.telegram_fakes import FakeBot, _empty_projects, _make_router, make_cfg
from tests.test_codex_app_server_runner import THREAD, Fake
from tests.test_new_drops_queue import _msg, _wait_for
from tests.test_prespawn_guard_coverage import _guard_settings
from untether import arrival_mode
from untether.config import ProjectConfig, ProjectsConfig
from untether.context import RunContext
from untether.markdown import MarkdownPresenter
from untether.model import ResumeToken
from untether.router import AutoRouter, RunnerEntry
from untether.runner_bridge import (
    ExecBridgeConfig,
    IncomingMessage,
    RunningTask,
    handle_message,
)
from untether.runner_bridge import running_task_is_idle_after_result as _idle_now
from untether.runners import codex_app_server as gate
from untether.runners import codex_reads
from untether.runners.claude import ClaudeRunner
from untether.runners.codex import CodexRunner
from untether.runners.codex_reads import CodexReadError
from untether.runners.mock import Return, ScriptRunner
from untether.runners.run_options import EngineRunOptions, apply_run_options
from untether.settings import TelegramTopicsSettings
from untether.telegram import loop as telegram_loop
from untether.telegram import settings_barrier
from untether.telegram.bridge import TelegramBridgeConfig
from untether.telegram.chat_prefs import ChatPrefsStore
from untether.telegram.chat_sessions import ChatSessionStore, resolve_sessions_path
from untether.telegram.commands.cancel import handle_cancel, pause_saved_goal
from untether.telegram.topic_state import TopicStateStore, resolve_state_path
from untether.transport import MessageRef
from untether.transport_runtime import TransportRuntime
from untether.utils import subprocess
from untether.utils.paths import (
    reset_run_base_dir,
    reset_run_channel_id,
    set_run_base_dir,
    set_run_channel_id,
)

pytestmark = pytest.mark.anyio

project = _rt.project
gate_calls = _rt.gate_calls
_fresh_cache = _rt._fresh_cache

_pause_goal = codex_reads.pause_goal  # conftest replaces it per test
PAUSE = {"threadId": THREAD, "status": "paused", "origin": "user"}
Act = Callable[[Any, dict[Any, Any]], Any]


@pytest.fixture(autouse=True)
def _app_server_on(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(gate, "APP_SERVER_ACTIVE", True)
    yield
    arrival_mode.install_plan_auto_check(None)


def _switch_to(mode: str | None) -> None:
    """The chat is in *mode* now, stricter than the one its turn runs in."""
    arrival_mode.install_plan_auto_check(None, lambda *_: mode)


async def _chat(
    runner: CodexRunner,
    act: Act,
    options: EngineRunOptions | None = None,
    *,
    transport: Any = None,
    resume: ResumeToken | None = None,
) -> list[str]:
    """One message to *runner*; ``act`` runs beside it. Returns what was sent."""
    default, cfg, running = _ex._bridge(runner)
    transport = transport or default
    cfg = replace(cfg, transport=transport)
    token = set_run_channel_id(123)
    with anyio.fail_after(20), apply_run_options(options):
        async with anyio.create_task_group() as tg:
            tg.start_soon(act, transport, running)
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(channel_id=123, message_id=10, text="goal"),
                resume_token=resume,
                running_tasks=running,
            )
    reset_run_channel_id(token)
    return _ex._texts(transport)


def _stop(running: dict[Any, Any], *, new: bool = False) -> None:
    for task in list(running.values()):
        if new:
            task.reset.set()
        task.cancel_requested.set()


def _live(fake: Fake, **attrs: Any) -> gate.CodexAppServerRunner:
    runner = _rt._runner(fake, **{"live_poll_s": 0.05, **attrs})
    runner.keep_live = True
    return runner


async def _turn(n: int) -> Any:
    while (s := gate._RUNS_BY_THREAD.get(THREAD)) is None or s.turn_id != f"turn-{n}":
        await anyio.sleep(0.01)
    return s


def _methods(fake: Fake) -> list[str]:
    wanted = ("thread/goal/get", "thread/goal/set", "turn/interrupt")
    return [m["method"] for m in fake.received() if m.get("method") in wanted]


# --- the person stops the run ------------------------------------------------


@pytest.mark.parametrize("new", [False, True], ids=["/cancel", "/new"])
async def test_a_stop_pauses_the_goal_first(
    tmp_path: Path, project: Path, gate_calls: list[str], new: bool
) -> None:
    fake = Fake(tmp_path, goal="active")

    async def act(_transport: Any, running: dict[Any, Any]) -> None:
        await _turn(2)
        _stop(running, new=new)

    texts = await _chat(_live(fake), act)
    assert _methods(fake) == ["thread/goal/set", "turn/interrupt"]
    assert fake.requests("thread/goal/set") == [PAUSE]
    # After /new nobody goes on with it.
    assert sum("goal is paused" in t for t in texts) == (0 if new else 1)


@pytest.mark.parametrize("status", [None, "paused", "complete", "usageLimited"])
async def test_without_an_active_goal_a_stop_is_as_before(
    tmp_path: Path, project: Path, gate_calls: list[str], status: str | None
) -> None:
    fake = Fake(tmp_path, goal=status) if status else Fake(tmp_path, hold_turn=True)

    async def act(_transport: Any, running: dict[Any, Any]) -> None:
        await _turn(2 if status else 1)
        _stop(running)

    texts = await _chat(_live(fake), act)
    assert _methods(fake) == ["turn/interrupt"]
    assert not any("goal" in t for t in texts)


@pytest.mark.parametrize("second_try", [True, None, False])
async def test_a_refused_pause_is_tried_again_once_codex_is_gone(
    tmp_path: Path,
    project: Path,
    gate_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
    second_try: bool | None,
) -> None:
    fake = Fake(tmp_path, goal="active", goal_error="busy")
    tried: list[bool] = []

    async def pause(_runner: Any, thread_id: str) -> bool | None:
        tried.append(thread_id in gate._RUNS_BY_THREAD)
        if second_try is False:
            raise CodexReadError("timeout")
        return second_try

    monkeypatch.setattr(codex_reads, "pause_goal", pause)

    async def act(_transport: Any, running: dict[Any, Any]) -> None:
        await _turn(2)
        _stop(running)

    texts = await _chat(_live(fake), act)
    assert tried == [False]
    assert any("goal is paused" in t for t in texts) is (second_try is True)
    assert any("couldn't pause" in t for t in texts) is (second_try is False)


@pytest.mark.parametrize("turn", ["turn 1", "turn 2"])
@pytest.mark.parametrize("outcome", [True, None, "failed"])
async def test_exec_pauses_it_once_its_process_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: Any, turn: str
) -> None:
    """Exec takes no requests. A read that fails says nothing about a goal, but a
    second turn does (#1992)."""
    steps = _ex.ONE[:2] if turn == "turn 1" else [*_ex.ONE, _ex.TURN, _ex.COMMAND]
    runner = _ex._codex(tmp_path, *steps, 60)
    tried: list[tuple[str, bool]] = []

    async def pause(_runner: Any, thread_id: str) -> bool | None:
        tried.append((thread_id, _ex._alive(runner.last_pid)))
        if outcome == "failed":
            raise CodexReadError("prespawn_blocked")
        return outcome

    monkeypatch.setattr(codex_reads, "pause_goal", pause)

    async def act(_transport: Any, running: dict[Any, Any]) -> None:
        await _stop_in(turn, runner, running)

    texts = await _chat(runner, act)
    assert tried == [(_ex.THREAD, False)]
    assert sum("goal is paused" in t for t in texts) == (outcome is True)
    failed = outcome == "failed" and turn == "turn 2"
    assert sum("couldn't pause" in t for t in texts) == failed


async def test_exec_a_goal_turn_counts_before_its_lines_are_handled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1992: the bridge is still sending the first answer."""
    runner = _ex._codex(tmp_path, *_ex.ONE, _ex.TURN, 60)
    transport = _SlowTransport("ONE")

    async def pause(_runner: Any, _thread_id: str) -> bool | None:
        raise CodexReadError("prespawn_blocked")

    monkeypatch.setattr(codex_reads, "pause_goal", pause)

    async def act(_transport: Any, running: dict[Any, Any]) -> None:
        await transport.sending.wait()
        while not getattr(runner.current_stream, "own_turn_started", False):
            await anyio.sleep(0.01)
        _stop(running)
        transport.release.set()

    texts = await _chat(runner, act, transport=transport)
    assert sum("couldn't pause" in t for t in texts) == 1


@pytest.mark.parametrize("others", [0, 1])
async def test_the_stopped_run_does_not_count_against_its_own_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, others: int
) -> None:
    """#1992: with ``max_concurrent_engine_runs = 1``, and another run at work."""
    runner = _ex._codex(tmp_path, *_ex.ONE, _ex.TURN, 60)
    fake = Fake(tmp_path, goal="active")
    support = gate.AppServerSupport(version="0.180.0", problems=())
    monkeypatch.setattr(gate, "codex_app_server_support", lambda _cmd: support)
    helper = CodexRunner(codex_cmd=str(fake.cmd), extra_args=[])
    monkeypatch.setattr(
        codex_reads,
        "pause_goal",
        lambda _runner, thread_id: _pause_goal(helper, THREAD),
    )
    monkeypatch.setattr(subprocess, "_LIVE_ENGINE_SUBPROCESSES", 0)

    async def act(_transport: Any, running: dict[Any, Any]) -> None:
        while not any(task.resume for task in running.values()):
            await anyio.sleep(0.01)
        limit = {"max_concurrent_engine_runs": 1, "prespawn_ram_block_mb": 0}
        _guard_settings(monkeypatch, tmp_path, **limit)
        subprocess._incr_live_engine_subprocesses(others)
        await _stop_in("turn 2", runner, running)

    texts = await _chat(runner, act)
    assert fake.requests("thread/goal/set") == ([] if others else [PAUSE])
    assert sum("goal is paused" in t for t in texts) == 1 - others
    assert sum("couldn't pause" in t for t in texts) == others
    refused = runner._check_prespawn_ram_guard(None)
    assert (refused is not None) == bool(others)  # an ordinary run


@pytest.mark.parametrize("transport", ["app-server", "exec"])
async def test_a_resumed_run_stopped_before_codex_named_its_session(
    tmp_path: Path,
    project: Path,
    gate_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
    transport: str,
) -> None:
    runner: CodexRunner = (
        _live(Fake(tmp_path, hang_after_init=True))
        if transport == "app-server"
        else _ex._codex(tmp_path, 60)
    )
    tried: list[str] = []

    async def pause(_runner: Any, thread_id: str) -> bool:
        tried.append(thread_id)
        return True

    monkeypatch.setattr(codex_reads, "pause_goal", pause)

    async def act(_transport: Any, running: dict[Any, Any]) -> None:
        while runner.last_pid is None:
            await anyio.sleep(0.01)
        _stop(running)

    await _chat(runner, act, resume=ResumeToken("codex", THREAD))
    assert tried == [THREAD]


async def test_a_goal_first_heard_of_during_the_interrupt_is_paused_too(
    tmp_path: Path,
    project: Path,
    gate_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update = {"threadId": THREAD, "goal": {"status": "active"}}
    note = {"method": "thread/goal/updated", "params": update}
    fake = Fake(tmp_path, hold_turn=True, on_interrupt=[note])
    tried: list[str] = []

    async def pause(_runner: Any, thread_id: str) -> bool:
        tried.append(thread_id)
        return True

    monkeypatch.setattr(codex_reads, "pause_goal", pause)

    async def act(_transport: Any, running: dict[Any, Any]) -> None:
        await _turn(1)
        _stop(running)

    texts = await _chat(_live(fake), act)
    assert tried == [THREAD] and sum("goal is paused" in t for t in texts) == 1


@pytest.mark.parametrize("wrapper", ["no resume line", "reasoning warning", "both"])
async def test_the_wrappers_around_a_runner_hide_nothing(
    tmp_path: Path, project: Path, gate_calls: list[str], wrapper: str
) -> None:
    from untether.telegram.commands.executor import _PreludeRunner, _ResumeLineProxy

    fake = Fake(tmp_path, goal="active")
    runner: Any = _live(fake)
    if wrapper != "reasoning warning":
        runner = _ResumeLineProxy(runner)
    if wrapper != "no resume line":
        runner = _PreludeRunner(runner, [])

    async def act(transport: Any, running: dict[Any, Any]) -> None:
        await _turn(2)
        _switch_to("Safe")
        while not any("goal is paused" in t for t in _ex._texts(transport)):
            await anyio.sleep(0.01)
        gate._RUNS_BY_THREAD[THREAD].goal_status = "active"  # started again
        _switch_to(None)
        _stop(running)

    texts = await _chat(runner, act)
    assert fake.requests("thread/goal/set") == [PAUSE] * 2
    assert sum("goal is paused" in t for t in texts) == 2


async def test_a_pause_confirmed_only_during_the_teardown_is_said(
    tmp_path: Path,
    project: Path,
    gate_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def too_late(session_id: str, **_: Any) -> bool:
        gate._RUNS_BY_THREAD[session_id].goal_status = "paused"
        return False

    monkeypatch.setattr(gate, "pause_goal", too_late)

    async def act(_transport: Any, running: dict[Any, Any]) -> None:
        await _turn(2)
        _stop(running)

    texts = await _chat(_live(Fake(tmp_path, goal="active")), act)
    assert sum("goal is paused" in t for t in texts) == 1


async def test_the_next_message_waits_until_the_goal_is_paused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chat's first run holds its session through the event it hands out."""
    runner = _ex._codex(tmp_path, *_ex.ONE, _ex.TURN, 60)
    _, cfg, running = _ex._bridge(runner)
    free: list[anyio.Event] = []
    held: list[bool] = []

    async def known(_token: ResumeToken, event: anyio.Event) -> None:
        free.append(event)

    async def pause(_runner: Any, _thread_id: str) -> bool:
        held.append(not free[0].is_set())
        return True

    monkeypatch.setattr(codex_reads, "pause_goal", pause)

    async def stop() -> None:
        while not free:
            await anyio.sleep(0.01)
        await anyio.sleep(0.1)
        _stop(running)

    with anyio.fail_after(20):
        async with anyio.create_task_group() as tg:
            tg.start_soon(stop)
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(channel_id=123, message_id=10, text="goal"),
                resume_token=None,
                running_tasks=running,
                on_thread_known=known,
            )
    assert held == [True] and free[0].is_set()


class _BusyGroup(_ex.FakeTransport):
    """A group at Telegram's limit: the "cancelled" card waits in the queue."""

    def __init__(self) -> None:
        super().__init__()
        self.release = anyio.Event()

    async def edit(self, *, ref: Any, message: Any, wait: bool = True) -> Any:
        if "cancelled" in message.text:
            await self.release.wait()
        return await super().edit(ref=ref, message=message, wait=wait)

    async def send(self, *, channel_id: Any, message: Any, options: Any = None) -> Any:
        if "cancelled" in message.text:
            await self.release.wait()
        return await super().send(
            channel_id=channel_id, message=message, options=options
        )


CONTINUE = ResumeToken("codex", "", is_continue=True)
OTHER = "0199a213-81c0-7800-8aa1-bbab2a035a54"


async def _idle(_transport: Any, _running: dict[Any, Any]) -> None:
    return


async def _stop_in(turn: str, runner: CodexRunner, running: dict[Any, Any]) -> None:
    """Once *turn* is at work; back when Codex is gone."""
    while not any(task.resume for task in running.values()):
        await anyio.sleep(0.01)
    while turn == "turn 2" and not getattr(
        getattr(runner.current_stream, "engine_state", None), "turn_open", False
    ):
        await anyio.sleep(0.01)
    _stop(running)
    while _ex._alive(runner.last_pid):
        await anyio.sleep(0.01)


@pytest.mark.parametrize("wrapped", [False, True], ids=["", "no resume line"])
@pytest.mark.parametrize("turn", ["turn 1", "turn 2"])
async def test_continue_behind_a_stop_starts_after_the_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, turn: str, wrapped: bool
) -> None:
    """#1991: it names no session, so the goal it would go on with has to be
    paused first, and that doesn't wait for the card."""
    from untether.telegram.commands.executor import _ResumeLineProxy

    (tmp_path / "next").mkdir()
    steps = _ex.ONE[:2] if turn == "turn 1" else [*_ex.ONE, _ex.TURN]
    runner = _ex._codex(tmp_path, *steps, 60)
    after = _ex._codex(tmp_path / "next", *_ex.ONE)
    transport, pausing = _BusyGroup(), anyio.Event()
    started_before: list[bool] = []
    answers: list[str] = []

    async def pause(_runner: Any, _thread_id: str) -> bool:
        pausing.set()
        await anyio.sleep(0.3)
        started_before.append(after.last_pid is not None)
        return True

    monkeypatch.setattr(codex_reads, "pause_goal", pause)

    async def act(_transport: Any, running: dict[Any, Any]) -> None:
        await _stop_in(turn, runner, running)
        with anyio.move_on_after(1):
            await pausing.wait()
        answers.extend(await _chat(after, _idle, resume=CONTINUE))
        transport.release.set()

    shown: Any = _ResumeLineProxy(runner) if wrapped else runner
    texts = await _chat(shown, act, transport=transport)
    assert started_before == [False]
    assert any("ONE" in t for t in answers)
    assert sum("goal is paused" in t for t in texts) == 1
    cards = [*texts, *(c["message"].text for c in transport.edit_calls)]
    assert sum("cancelled" in t for t in cards) == 1
    assert not runner_module._FOLDER_RUNS


async def test_continue_behind_a_stop_before_the_launch_waits_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "next").mkdir()
    runner = _ex._codex(tmp_path, *_ex.ONE)
    after = _ex._codex(tmp_path / "next", *_ex.ONE)
    transport, pausing = _SlowTransport("starting"), anyio.Event()
    started_before: list[bool] = []

    async def pause(_runner: Any, _thread_id: str) -> bool:
        pausing.set()
        await anyio.sleep(0.3)
        started_before.append(after.last_pid is not None)
        return True

    monkeypatch.setattr(codex_reads, "pause_goal", pause)

    async def act(_transport: Any, running: dict[Any, Any]) -> None:
        await transport.sending.wait()
        _stop(running)
        transport.release.set()
        await pausing.wait()
        await _chat(after, _idle, resume=CONTINUE)

    await _chat(runner, act, transport=transport, resume=ResumeToken("codex", THREAD))
    assert started_before == [False] and after.last_pid is not None


@pytest.mark.parametrize("other", ["project", "session"])
async def test_a_pause_holds_up_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    (tmp_path / "next").mkdir()
    runner = _ex._codex(tmp_path, *_ex.ONE, _ex.TURN, 60)
    started = {**_ex.STARTED, "thread_id": OTHER}
    beside = _ex._codex(tmp_path / "next", started, *_ex.TWO)
    pausing, release = anyio.Event(), anyio.Event()
    answers: list[str] = []

    async def pause(_runner: Any, _thread_id: str) -> bool:
        pausing.set()
        await release.wait()
        return True

    monkeypatch.setattr(codex_reads, "pause_goal", pause)

    async def act(_transport: Any, running: dict[Any, Any]) -> None:
        await _stop_in("turn 2", runner, running)
        await pausing.wait()
        base = set_run_base_dir(tmp_path / "next" if other == "project" else None)
        resume = CONTINUE if other == "project" else ResumeToken("codex", OTHER)
        with anyio.fail_after(4):
            answers.extend(await _chat(beside, _idle, resume=resume))
        reset_run_base_dir(base)
        release.set()

    await _chat(runner, act)
    assert any("TWO" in t for t in answers)


@pytest.mark.parametrize("how", ["error", "cancelled"])
async def test_a_pause_that_breaks_off_holds_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    runner = _ex._codex(tmp_path, *_ex.ONE[:2], 60)
    transport, cfg, running = _ex._bridge(runner)
    free: list[anyio.Event] = []
    whole = anyio.CancelScope()

    async def known(_token: ResumeToken, event: anyio.Event) -> None:
        free.append(event)

    async def pause(_runner: Any, _thread_id: str) -> bool:
        if how == "error":
            raise RuntimeError("anything")
        whole.cancel()
        await anyio.sleep(5)
        return True

    monkeypatch.setattr(codex_reads, "pause_goal", pause)
    with anyio.fail_after(20):
        async with anyio.create_task_group() as tg:
            tg.start_soon(_stop_in, "turn 1", runner, running)
            with whole:
                await handle_message(
                    cfg,
                    runner=runner,
                    incoming=IncomingMessage(channel_id=123, message_id=10, text="go"),
                    resume_token=None,
                    running_tasks=running,
                    on_thread_known=known,
                )
    assert free[0].is_set() and not running
    assert not runner_module._FOLDER_RUNS
    assert runner.lock_for(ResumeToken("codex", _ex.THREAD)).value == 1
    if how == "error":
        assert any("cancelled" in c["message"].text for c in transport.edit_calls)


async def test_a_card_that_cannot_be_sent_does_not_skip_the_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import untether.runner_bridge as bridge

    runner = _ex._codex(tmp_path, *_ex.ONE[:2], 60)
    tried: list[str] = []
    original = bridge.send_result_message

    async def pause(_runner: Any, thread_id: str) -> bool:
        tried.append(thread_id)
        return True

    async def send(*args: Any, **kw: Any) -> Any:
        if kw.get("delete_tag") == "cancel":
            raise RuntimeError("Telegram is down")
        return await original(*args, **kw)

    monkeypatch.setattr(codex_reads, "pause_goal", pause)
    monkeypatch.setattr(bridge, "send_result_message", send)

    async def act(_transport: Any, running: dict[Any, Any]) -> None:
        while not any(task.resume for task in running.values()):
            await anyio.sleep(0.01)
        _stop(running)

    with pytest.raises(ExceptionGroup) as failed:
        await _chat(runner, act)
    assert failed.group_contains(RuntimeError, match="Telegram is down")
    assert tried == [_ex.THREAD]


async def test_a_run_that_breaks_off_still_frees_its_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise the chat's next message waits for ever."""
    from untether.telegram.commands import executor

    event = anyio.Event()
    known: list[anyio.Event] = []

    async def breaks_off(*_args: Any, on_thread_known: Any, **_kw: Any) -> None:
        await on_thread_known(ResumeToken("codex", THREAD), event)
        raise RuntimeError("anything")

    async def on_thread_known(_token: ResumeToken, free: anyio.Event) -> None:
        known.append(free)

    monkeypatch.setattr(executor, "handle_message", breaks_off)
    runner = _ex._codex(tmp_path, *_ex.ONE)
    _, cfg, running = _ex._bridge(runner)
    runtime = TransportRuntime(router=_make_router(runner), projects=_empty_projects())
    await executor._run_engine(
        exec_cfg=cfg,
        runtime=runtime,
        running_tasks=running,
        chat_id=123,
        user_msg_id=10,
        text="go",
        resume_token=None,
        context=None,
        on_thread_known=on_thread_known,
    )
    assert known == [event] and event.is_set()


@pytest.mark.parametrize("switched", ["before", "before, already paused", "after"])
async def test_a_turn_that_turns_out_to_be_the_goals_is_stopped_too(
    switched: str,
) -> None:
    """Taken for the written follow-up's until Codex's answer names another."""
    runner = _rt._bare_runner()
    state = _rt._app_state(runner)
    state.thread_id, state.live_mode, state.completed_turns = THREAD, True, 1
    state.goal_status = "active"
    wait = gate._StartWait(command_uuid="f1", text="x")
    wait.rid, wait.sent = 7, True
    state.pending_start = wait
    state.followup_rids.add(7)
    token = set_run_channel_id(123)
    try:
        if switched != "after":
            _switch_to("Safe")
        turn = gate.cas.Turn(id="goal", status="inProgress")
        runner._on_turn_started(turn, state=state)
        assert state.turn_reason == "followup" and not state.outbox
        _switch_to("Safe")
        if switched == "before, already paused":
            state.goal_status = "paused"
        answer = gate.Response(
            id=7, method="turn/start", result={"turn": {"id": "mine"}}, error=None
        )
        runner._on_response(answer, state=state, resume=None)
    finally:
        reset_run_channel_id(token)
    stop = {"threadId": THREAD, "turnId": "goal"}
    interrupted = ("request", "turn/interrupt", stop) in state.outbox
    assert interrupted is (switched != "after")  # that one was at work already
    asked = ("request", "thread/goal/set", PAUSE) in state.outbox
    assert asked is (switched == "before")


@pytest.mark.parametrize("live", [True, False])
async def test_stop_on_an_approval_card_pauses_the_goal(live: bool) -> None:
    """Before Codex ends the turn: without live sessions nothing goes out after."""
    runner = _rt._bare_runner()
    state = _rt._app_state(runner)
    state.thread_id, state.live_mode = THREAD, live
    state.goal_status = "active"
    card = SimpleNamespace(
        answer="stop",
        method="item/commandExecution/requestApproval",
        label="ls",
        action_id="a",
        turn_id="turn-1",
    )
    runner._close_card(state, "r1", card)
    assert state.outbox == [("request", "thread/goal/set", PAUSE)]
    answer = gate.Response(id=9, method="thread/goal/set", result={}, error=None)
    runner._on_response(answer, state=state, resume=None)
    assert state.goal_notice == codex_reads.goal_notice(True)


async def test_a_resumed_run_stopped_before_its_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _ex._codex(tmp_path, *_ex.ONE)
    transport = _SlowTransport("starting")
    tried: list[str] = []

    async def pause(_runner: Any, thread_id: str) -> bool:
        tried.append(thread_id)
        return True

    monkeypatch.setattr(codex_reads, "pause_goal", pause)

    async def act(_transport: Any, running: dict[Any, Any]) -> None:
        await transport.sending.wait()
        _stop(running)
        transport.release.set()

    resume = ResumeToken("codex", THREAD)
    texts = await _chat(runner, act, transport=transport, resume=resume)
    assert tried == [THREAD] and not any("ONE" in t for t in texts)


def test_what_codex_says_last_about_the_goal_counts() -> None:
    runner = _rt._bare_runner()
    state = _rt._app_state(runner)
    state.thread_id = THREAD

    def update(status: str | None) -> gate.Notification:
        goal = {"status": status} if status else None
        params = {"threadId": THREAD, "goal": goal}
        return gate.Notification(method="thread/goal/updated", params=params)

    runner._note_goal(update("active"), state)
    assert state.goal_status == "active"
    # A refused pause isn't owed to the goal after this one.
    state.goal_asked = state.goal_refused = True
    runner._note_goal(update(None), state)
    assert state.goal_status is None
    assert not state.goal_asked and not state.goal_refused


# --- the chat goes to a stricter mode ----------------------------------------


async def test_a_stricter_mode_pauses_the_goal_and_lets_its_turn_end(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    fake = Fake(tmp_path, goal="active")

    async def act(transport: Any, running: dict[Any, Any]) -> None:
        state = await _turn(2)
        await anyio.sleep(0.2)
        assert not fake.requests("thread/goal/set")  # the same mode: it goes on
        _switch_to("Safe")
        while not any("goal is paused" in t for t in _ex._texts(transport)):
            await anyio.sleep(0.01)
        await anyio.sleep(0.2)
        assert state.turn_open and not fake.requests("turn/interrupt")
        _stop(running)

    texts = await _chat(_live(fake), act)
    assert fake.requests("thread/goal/set") == [PAUSE]  # once, /cancel included
    (notice,) = [t for t in texts if "goal is paused" in t]
    assert "Safe" in notice


async def test_a_goals_turn_that_starts_after_the_switch_is_stopped(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    switched = tmp_path / "switched"
    fake = Fake(tmp_path, goal="active", turn_3_after=str(switched))

    async def act(_transport: Any, running: dict[Any, Any]) -> None:
        await _turn(2)
        _switch_to("Safe")
        switched.touch()
        state = await _turn(3)
        while state.turn_open:
            await anyio.sleep(0.01)
        _stop(running)

    # No check between the turns: the start of the turn itself has to do it.
    texts = await _chat(_live(fake, live_poll_s=30), act)
    assert fake.requests("thread/goal/set") == [PAUSE]
    assert fake.requests("turn/interrupt") == [{"threadId": THREAD, "turnId": "turn-3"}]
    assert sum("goal is paused" in t for t in texts) == 1


class _SlowTransport(_ex.FakeTransport):
    """Telegram takes its time with the first answer."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.text, self.sending, self.release = text, anyio.Event(), anyio.Event()

    async def send(self, *, channel_id: Any, message: Any, options: Any = None) -> Any:
        if self.text in message.text:
            self.sending.set()
            await self.release.wait()
        return await super().send(
            channel_id=channel_id, message=message, options=options
        )


async def test_a_switch_counts_while_an_answer_is_still_being_sent(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    fake = Fake(tmp_path, goal="active", goal_before_end=True)
    transport = _SlowTransport("done")

    async def act(_transport: Any, running: dict[Any, Any]) -> None:
        await transport.sending.wait()
        _switch_to("Safe")
        while not fake.requests("thread/goal/set"):
            await anyio.sleep(0.01)
        transport.release.set()
        await anyio.sleep(0.2)
        _stop(running)

    await _chat(_live(fake), act, transport=transport)
    assert fake.requests("thread/goal/set")[0] == PAUSE


async def test_exec_a_switch_counts_while_an_answer_is_still_being_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrote = tmp_path / "wrote"
    runner = _ex._codex(
        tmp_path,
        *_ex.ONE,
        *_ex.TWO,
        1.0,
        _ex.TURN,
        tail=f"time.sleep(0.7)\nopen({str(wrote)!r}, 'w').close()",
    )
    transport = _SlowTransport("ONE")

    async def pause(_runner: Any, _thread_id: str) -> bool:
        return True

    monkeypatch.setattr(codex_reads, "pause_goal", pause)

    async def act(_transport: Any, _running: dict[Any, Any]) -> None:
        await transport.sending.wait()
        await anyio.sleep(0.4)  # turn 2 is over by now, in the mode of before
        _switch_to("Safe")
        await anyio.sleep(2)
        transport.release.set()

    texts = await _chat(runner, act, transport=transport)
    assert not wrote.exists()
    assert any("TWO" in t for t in texts)  # that answer isn't lost
    assert sum("goal is paused" in t for t in texts) == 1


async def test_exec_stops_before_a_goals_turn_in_the_old_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrote = tmp_path / "wrote"
    runner = _ex._codex(
        tmp_path,
        *_ex.ONE,
        0.3,
        _ex.TURN,
        tail=f"time.sleep(1.5)\nopen({str(wrote)!r}, 'w').close()",
    )
    _switch_to("Safe")

    async def pause(_runner: Any, _thread_id: str) -> bool:
        assert not _ex._alive(runner.last_pid)
        return True

    monkeypatch.setattr(codex_reads, "pause_goal", pause)

    async def act(_transport: Any, _running: dict[Any, Any]) -> None:
        return

    texts = await _chat(runner, act)
    (notice,) = [t for t in texts if "goal is paused" in t]
    assert "Safe" in notice and any("ONE" in t for t in texts)
    await anyio.sleep(1.5)
    assert not wrote.exists()


async def test_a_crons_goal_keeps_the_crons_own_mode(tmp_path: Path) -> None:
    runner = _ex._codex(tmp_path, *_ex.ONE, *_ex.TWO)
    _switch_to("Safe")

    async def act(_transport: Any, _running: dict[Any, Any]) -> None:
        return

    options = EngineRunOptions(unattended_trigger="cron:x")
    texts = await _chat(runner, act, options)
    assert any("TWO" in t for t in texts) and not any("paused" in t for t in texts)


# --- a process of its own ----------------------------------------------------


@pytest.mark.parametrize(
    ("scenario", "result", "asked"),
    [
        ({"goal": "active"}, True, ["thread/goal/get", "thread/goal/set"]),
        ({"goal": "complete"}, None, ["thread/goal/get"]),
        ({}, None, ["thread/goal/get"]),
        (
            {"goal": "active", "goal_error": "x"},
            False,
            ["thread/goal/get", "thread/goal/set"],
        ),
    ],
    ids=["active", "complete", "no goal", "refused"],
)
async def test_the_short_lived_process_pauses_only_an_active_goal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: dict[str, Any],
    result: bool | None,
    asked: list[str],
) -> None:
    fake = Fake(tmp_path, **scenario)
    support = gate.AppServerSupport(version="0.180.0", problems=())
    monkeypatch.setattr(gate, "codex_app_server_support", lambda _cmd: support)
    runner = CodexRunner(codex_cmd=str(fake.cmd), extra_args=[])
    assert await _pause_goal(runner, THREAD) is result
    assert _methods(fake) == asked
    assert not fake.requests("thread/start") and not fake.requests("turn/start")


async def test_a_refused_pause_is_tried_again_at_the_goals_next_turn(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    after = tmp_path / "after"
    fake = Fake(tmp_path, goal="active", goal_error="busy", turn_3_after=str(after))

    async def act(transport: Any, running: dict[Any, Any]) -> None:
        await _turn(2)
        _switch_to("Safe")
        await anyio.sleep(0.3)
        after.touch()
        state = await _turn(3)
        while state.turn_open:
            await anyio.sleep(0.01)
        _stop(running)

    texts = await _chat(_live(fake), act)
    # Once for the switch, once for that turn (stopped as well), once for the stop.
    assert len(fake.requests("thread/goal/set")) == 3
    assert {"threadId": THREAD, "turnId": "turn-3"} in fake.requests("turn/interrupt")
    told = [t for t in texts if "couldn't pause" in t and "Safe" in t]
    assert len(told) == 1


@pytest.mark.parametrize("error", ["lost", "disk full"])
async def test_an_error_on_the_way_is_a_read_error_or_a_failed_pause(
    monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    async def read(_runner: Any, _calls: Any, *, then: Any) -> Any:
        if error == "disk full":
            raise OSError(28, "No space left on device")
        assert then({"thread/goal/get": {"goal": {"status": "active"}}})
        raise CodexReadError("exited")

    monkeypatch.setattr(codex_reads, "app_server_read", read)
    runner = CodexRunner(codex_cmd="codex", extra_args=[])
    if error == "lost":  # it has an active goal, and nobody knows
        assert await _pause_goal(runner, THREAD) is False
    else:
        with pytest.raises(CodexReadError):
            await _pause_goal(runner, THREAD)


async def test_a_codex_that_hangs_does_not_hold_the_chats_next_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def hangs(_cmd: str) -> Any:
        time.sleep(3)

    monkeypatch.setattr(gate, "codex_app_server_support", hangs)
    monkeypatch.setattr(codex_reads, "PAUSE_TIMEOUT_S", 0.2)
    with anyio.fail_after(1.5), pytest.raises(CodexReadError, match="timeout"):
        await _pause_goal(CodexRunner(codex_cmd="codex", extra_args=[]), THREAD)


async def test_a_goal_started_again_is_paused_at_the_next_switch_too(
    tmp_path: Path, project: Path, gate_calls: list[str]
) -> None:
    fake = Fake(tmp_path, goal="active")

    async def act(transport: Any, running: dict[Any, Any]) -> None:
        state = await _turn(2)
        for n in (1, 2):
            _switch_to("Safe")
            while sum("is paused" in t for t in _ex._texts(transport)) < n:
                await anyio.sleep(0.01)
            _switch_to(None)
            state.goal_status = "active"  # "carry on with the goal"
        _stop(running)

    with anyio.fail_after(8):
        await _chat(_live(fake), act)
    assert fake.requests("thread/goal/set") == [PAUSE] * 3


# --- /cancel with no run at work (#1993) --------------------------------------

SAVED = ResumeToken("codex", _ex.THREAD)
CHAT = 123


class _SavedChat:
    """The main loop after a restart: no run, and the saved session's goal is
    active. ``pause`` stands in for the short-lived process."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.runner: Any = _ex._codex(tmp_path, *_ex.ONE)
        self.transport = _ex.FakeTransport()
        self.path = tmp_path / "untether.toml"
        self.paused: list[str] = []
        self.started_before: list[bool] = []
        self.pausing, self.release = anyio.Event(), anyio.Event()
        self.release.set()
        self.outcome: Any = True
        self.cfg_changes: dict[str, Any] = {}
        self.router: AutoRouter | None = None
        (tmp_path / "alpha").mkdir()
        alpha = ProjectConfig("alpha", tmp_path / "alpha", Path(".worktrees"))
        self.projects = ProjectsConfig({"alpha": alpha}, None)
        monkeypatch.setattr(codex_reads, "pause_goal", self.pause)
        self.checks = 0  # under way
        monkeypatch.setattr(telegram_loop, "pause_saved_goal", self.check)

    async def check(self, *args: Any) -> None:
        self.checks += 1
        try:
            await pause_saved_goal(*args)
        finally:
            self.checks -= 1

    async def pause(self, _runner: Any, thread_id: str) -> bool | None:
        self.paused.append(thread_id)
        self.pausing.set()
        await anyio.sleep(0.2)
        await self.release.wait()
        self.started_before.append(getattr(self.runner, "last_pid", None) is not None)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    def beside_claude(self, default: str, project: str | None = None) -> None:
        """Both engines; *project*: the one of the default project."""
        claude = ScriptRunner([Return(answer="CLAUDE")], engine="claude")
        self.router = AutoRouter(
            entries=[
                RunnerEntry(engine=r.engine, runner=r) for r in (self.runner, claude)
            ],
            default_engine=default,
        )
        if project is not None:
            alpha = replace(self.projects.projects["alpha"], default_engine=project)
            self.projects = ProjectsConfig({"alpha": alpha}, "alpha")

    async def save(self, token: ResumeToken = SAVED, owner: int | None = None) -> None:
        store = ChatSessionStore(resolve_sessions_path(self.path))
        await store.set_session_resume(CHAT, owner, token)

    async def run(self, script: Callable[[], Any]) -> list[str]:
        cfg = TelegramBridgeConfig(
            bot=FakeBot(),
            runtime=TransportRuntime(
                router=self.router or _make_router(self.runner),
                projects=self.projects,
                config_path=self.path,
            ),
            chat_id=CHAT,
            startup_msg="",
            exec_cfg=ExecBridgeConfig(
                transport=self.transport,
                presenter=MarkdownPresenter(),
                final_notify=True,
            ),
            forward_coalesce_s=0.0,
            media_group_debounce_s=0.0,
            **{"session_mode": "chat", **self.cfg_changes},
        )

        async def poller(_cfg: Any) -> Any:
            async for msg in script():
                yield msg
            await anyio.sleep(0.6)
            await _wait_for(lambda: not self.checks, 10)

        with anyio.fail_after(30):
            await telegram_loop.run_main_loop(cfg, poller)
        return _ex._texts(self.transport)

    def says(self, text: str) -> int:
        return sum(text in t for t in _ex._texts(self.transport))


@pytest.fixture
def saved_chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _SavedChat:
    return _SavedChat(tmp_path, monkeypatch)


@pytest.mark.parametrize("show_resume_line", [True, False])
@pytest.mark.parametrize("then", ["name a fruit", "/continue name a fruit"])
@pytest.mark.parametrize("where", ["private", "group", "topic"])
async def test_cancel_pauses_the_goal_of_a_run_that_is_gone(
    saved_chat: _SavedChat, where: str, then: str, show_resume_line: bool
) -> None:
    chat, kw = saved_chat, {}
    chat.cfg_changes["show_resume_line"] = show_resume_line
    if where == "private":
        await chat.save()
    elif where == "group":
        kw = {"chat_type": "group", "sender_id": 5}
        await chat.save(owner=5)
    else:
        kw = {"chat_type": "supergroup", "is_forum": True, "thread_id": 7}
        chat.cfg_changes["topics"] = TelegramTopicsSettings(enabled=True, scope="all")
        store = TopicStateStore(resolve_state_path(chat.path))
        await store.set_context(CHAT, 7, RunContext("alpha"))
        await store.set_session_resume(CHAT, 7, SAVED)

    async def script() -> Any:
        yield replace(_msg("/cancel", 11), **kw)
        yield replace(_msg(then, 12), **kw)
        await _wait_for(lambda: chat.says("ONE"), 10)

    await chat.run(script)
    assert chat.paused == [SAVED.value] and chat.started_before == [False]
    assert chat.says("nothing running in this") == 1
    assert chat.says("goal is paused") == 1


async def test_cancel_answers_before_the_check_is_over(saved_chat: _SavedChat) -> None:
    chat = saved_chat
    await chat.save()
    chat.release, chat.outcome = anyio.Event(), None

    async def script() -> Any:
        yield _msg("/cancel", 11)
        await chat.pausing.wait()
        await _wait_for(lambda: chat.says("nothing running in this chat."), 1)
        chat.release.set()

    texts = await chat.run(script)
    assert [t for t in texts if "goal" in t] == []  # an ordinary chat


@pytest.mark.parametrize(
    ("outcome", "said"),
    [
        (False, "couldn't pause Codex's goal"),
        (CodexReadError("prespawn_blocked"), "couldn't check"),
        (CodexReadError("timeout"), "couldn't check"),
        (RuntimeError("anything"), "couldn't check"),
        # Codex's own answers: no goal can go on there.
        (CodexReadError("unsupported"), None),
        (CodexReadError("error", code=-32600, detail="thread not found"), None),
    ],
)
async def test_cancel_says_so_when_the_goal_could_not_be_paused(
    saved_chat: _SavedChat, outcome: Any, said: str | None
) -> None:
    chat = saved_chat
    await chat.save()
    chat.outcome = outcome

    async def script() -> Any:
        yield _msg("/cancel", 11)
        yield _msg("name a fruit", 12)  # never held for ever
        await _wait_for(lambda: chat.says("ONE"), 10)

    texts = await chat.run(script)
    assert chat.says("nothing running in this chat.") == 1
    told = [t for t in texts if "goal" in t]
    assert len(told) == (said is not None) and all(str(said) in t for t in told)


@pytest.mark.parametrize(
    "why", ["nothing saved", "stateless", "another engine", "another sender's"]
)
async def test_cancel_looks_only_at_the_chats_own_codex_session(
    saved_chat: _SavedChat, why: str
) -> None:
    chat, kw = saved_chat, {}
    if why == "stateless":
        chat.cfg_changes["session_mode"] = "stateless"
        await chat.save()
    elif why == "another engine":
        chat.runner = ScriptRunner([Return(answer="ok")], engine="claude")
        await chat.save()
        await chat.save(ResumeToken("claude", "c"))
    elif why == "another sender's":
        kw = {"chat_type": "group", "sender_id": 6}
        await chat.save(owner=5)

    async def script() -> Any:
        yield replace(_msg("/cancel", 11), **kw)

    texts = await chat.run(script)
    assert chat.paused == [] and texts[-1] == "nothing running in this chat."


async def test_cancel_leaves_a_session_alone_that_a_run_is_using(
    saved_chat: _SavedChat,
) -> None:
    """In another chat, say: its goal isn't this chat's to pause."""
    chat = saved_chat
    await chat.save()

    async def script() -> Any:
        async with chat.runner.lock_for(SAVED):
            yield _msg("/cancel", 11)
            await _wait_for(lambda: chat.says("nothing running"))
            await anyio.sleep(0.2)

    await chat.run(script)
    assert chat.paused == []


@pytest.mark.parametrize(
    ("card", "mine"),
    [
        (f"error · codex · 3s\n\n↩️ codex resume {_ex.THREAD}", True),
        (f"error · codex · 3s\n\n↩️ codex resume {OTHER}", False),
        (f"done · claude · 3s\n\nhi\n\n↩️ claude --resume {OTHER}", False),
        # Resume lines are hidden.
        ("error · codex · 3s\n\nhi", True),
        ("done · claude · 3s\n\nhi", False),
        ("working · claude · 3s\n\nhi", False),
        ("⚠️ Interrupted by an Untether restart — send your message again", True),
        ("🏓 pong — up 3m", False),
        (None, False),
    ],
    ids=[
        "its own",
        "another session",
        "claude",
        "codex, hidden",
        "claude, hidden",
        "claude at work",
        "a restart",
        "pong",
        "another person",
    ],
)
async def test_a_reply_is_about_that_card_only(
    saved_chat: _SavedChat, card: str | None, mine: bool
) -> None:
    chat = saved_chat
    chat.beside_claude("codex")
    claude = chat.router.entry_for_engine("claude").runner  # type: ignore[union-attr]
    claude.extract_resume = ClaudeRunner(claude_cmd="claude").extract_resume
    await chat.save()

    async def script() -> Any:
        msg = _msg("/cancel", 11, reply_to_message_id=3)
        yield replace(
            msg, reply_to_text=card or "hi", reply_to_is_self=card is not None
        )

    await chat.run(script)
    assert chat.paused == ([SAVED.value] if mine else [])


async def test_a_reply_in_a_supergroup_finds_the_senders_session(
    saved_chat: _SavedChat,
) -> None:
    """There, a reply's thread is its chain of replies, not a topic."""
    chat = saved_chat
    await chat.save(owner=5)
    group = {"chat_type": "supergroup", "sender_id": 5, "thread_id": 6}

    async def script() -> Any:
        msg = _msg("/cancel", 11, reply_to_message_id=8)
        card = f"error · codex · 3s\n\n↩️ codex resume {_ex.THREAD}"
        yield replace(msg, reply_to_text=card, reply_to_is_self=True, **group)

    await chat.run(script)
    assert chat.paused == [SAVED.value]


async def test_a_reply_to_its_own_card_counts_beside_another_run(
    saved_chat: _SavedChat,
) -> None:
    chat = saved_chat

    async def saved(_msg: Any) -> ResumeToken:
        return SAVED

    cfg = make_cfg(chat.transport, chat.runner)
    other = RunningTask(resume=ResumeToken("codex", OTHER))
    running = {MessageRef(channel_id=CHAT, message_id=3): other}
    for card in ("error · codex · 3s\n\nhi", f"↩️ codex resume {_ex.THREAD}"):
        assert chat.paused == []
        msg = _msg("/cancel", 11, reply_to_message_id=8)
        msg = replace(msg, reply_to_text=card, reply_to_is_self=True)
        await pause_saved_goal(cfg, msg, running, saved, lambda: False)
    assert chat.paused == [SAVED.value]


@pytest.mark.parametrize("mine", [True, False])
async def test_cancel_resolves_the_engine_as_a_prompt_does(
    saved_chat: _SavedChat, mine: bool
) -> None:
    """The default project's engine counts, not the global one."""
    chat = saved_chat
    chat.beside_claude(*(("claude", "codex") if mine else ("codex", "claude")))
    await chat.save()

    async def script() -> Any:
        yield _msg("/cancel", 11)
        yield _msg("name a fruit", 12)
        await _wait_for(lambda: chat.says("ONE" if mine else "CLAUDE"), 10)

    await chat.run(script)
    assert chat.paused == ([SAVED.value] if mine else [])


@pytest.mark.parametrize("why", ["settings", "removed project"])
async def test_cancel_says_so_when_the_session_cannot_be_looked_up(
    saved_chat: _SavedChat, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    chat, kw = saved_chat, {}
    await chat.save()
    if why == "settings":

        async def not_landed(*_args: Any, **_kw: Any) -> bool:
            return False

        monkeypatch.setattr(settings_barrier, "wait_before", not_landed)
    else:
        card = f"error · codex · 3s\n\n🏷 dir: gone\n\n↩️ codex resume {_ex.THREAD}"
        kw = {"reply_to_text": card, "reply_to_is_self": True}

    async def script() -> Any:
        msg = _msg("/cancel", 11, reply_to_message_id=3 if kw else None)
        yield replace(msg, **kw)

    await chat.run(script)
    assert chat.paused == [] and chat.says("couldn't check") == 1


async def test_cancel_reads_the_settings_sent_just_before_it(
    saved_chat: _SavedChat, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = saved_chat
    chat.beside_claude("claude")
    await chat.save()
    original, saving = ChatPrefsStore.set_default_engine, anyio.Event()

    async def slow(*args: Any, **kw: Any) -> None:
        await saving.wait()
        await original(*args, **kw)

    monkeypatch.setattr(ChatPrefsStore, "set_default_engine", slow)

    async def script() -> Any:
        yield _msg("/agent set codex", 10)
        yield _msg("/cancel", 11)
        yield _msg("name a fruit", 12)
        await _wait_for(lambda: chat.says("nothing running"), 2)  # doesn't wait
        assert not chat.paused
        saving.set()
        await _wait_for(lambda: chat.says("ONE"), 10)

    await chat.run(script)
    assert chat.paused == [SAVED.value] and chat.started_before == [False]


async def test_another_engines_continue_does_not_wait_for_the_check(
    saved_chat: _SavedChat,
) -> None:
    chat = saved_chat
    chat.beside_claude("codex")
    await chat.save()
    chat.release = anyio.Event()

    async def script() -> Any:
        yield _msg("/cancel", 11)
        await chat.pausing.wait()
        yield _msg("/continue /claude hi", 12)
        await _wait_for(lambda: chat.says("CLAUDE"))
        chat.release.set()

    await chat.run(script)


async def test_two_cancels_in_a_row_pause_it_once(saved_chat: _SavedChat) -> None:
    chat = saved_chat
    await chat.save()

    async def script() -> Any:
        yield _msg("/cancel", 11)
        yield _msg("/cancel", 12)

    await chat.run(script)
    assert chat.paused == [SAVED.value]
    assert chat.says("nothing running") == 2 and chat.says("goal is paused") == 1


async def test_new_right_behind_the_cancel_starts_at_once(
    saved_chat: _SavedChat,
) -> None:
    chat = saved_chat
    await chat.save(ResumeToken("codex", OTHER))
    chat.release = anyio.Event()

    async def script() -> Any:
        yield _msg("/cancel", 11)
        await chat.pausing.wait()
        yield _msg("/new", 12)
        await _wait_for(lambda: chat.says("cleared"))
        yield _msg("name a fruit", 13)
        await _wait_for(lambda: chat.says("ONE"), 10)
        chat.release.set()

    await chat.run(script)
    assert chat.says("goal is paused") == 0  # nobody goes on with it


@pytest.mark.parametrize("ended", ["crashed", "starting"])
async def test_cancel_beside_a_run_that_is_still_listed(
    saved_chat: _SavedChat, ended: str
) -> None:
    """Its process died and its last card is still being sent: /cancel can't reach
    Codex through it any more. One that is starting stops its own goal."""
    chat = saved_chat
    task = RunningTask(resume=SAVED if ended == "crashed" else None)

    async def saved(_msg: Any) -> ResumeToken:
        return SAVED

    cfg = make_cfg(chat.transport, chat.runner)
    running = {MessageRef(channel_id=CHAT, message_id=3): task}
    await pause_saved_goal(cfg, _msg("/cancel", 11), running, saved, lambda: False)
    assert chat.paused == ([SAVED.value] if ended == "crashed" else [])


@pytest.mark.parametrize("goal", ["active", "complete"])
async def test_cancel_after_codex_died_on_app_server(
    tmp_path: Path,
    project: Path,
    gate_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
    goal: str,
) -> None:
    """The whole way: a goal at work, Codex's process killed, then /cancel."""
    fake = Fake(tmp_path, goal=goal)
    runner = _live(fake)
    support = gate.AppServerSupport(version="0.180.0", problems=())
    monkeypatch.setattr(gate, "codex_app_server_support", lambda _cmd: support)
    monkeypatch.setattr(codex_reads, "pause_goal", _pause_goal)

    async def act(_transport: Any, _running: dict[Any, Any]) -> None:
        await _turn(2)
        os.kill(runner.last_pid, signal.SIGKILL)

    await _chat(runner, act)
    assert not fake.requests("thread/goal/set")

    async def saved(_msg: Any) -> ResumeToken:
        return ResumeToken("codex", THREAD)

    transport = _ex.FakeTransport()
    cfg = make_cfg(transport, runner)
    await pause_saved_goal(cfg, _msg("/cancel", 11), {}, saved, lambda: False)
    assert fake.requests("thread/goal/set") == ([PAUSE] if goal == "active" else [])
    assert len(_ex._texts(transport)) == (goal == "active")


async def test_an_idle_live_session_pauses_its_goal_itself(
    tmp_path: Path,
    project: Path,
    gate_calls: list[str],
    saved_chat: _SavedChat,
) -> None:
    """App-server between two turns, the thread still open: /cancel closes it."""
    fake = Fake(tmp_path)

    async def saved(_msg: Any) -> ResumeToken:
        return ResumeToken("codex", THREAD)

    replies = _ex.FakeTransport()

    async def act(_transport: Any, running: dict[Any, Any]) -> None:
        state = await _turn(1)
        while state.turn_open or not all(map(_idle_now, running.values())):
            await anyio.sleep(0.01)
        state.goal_status = "active"
        msg = _msg("/cancel", 11)
        async with anyio.create_task_group() as tg:
            cfg = make_cfg(replies, runner)
            tg.start_soon(handle_cancel, cfg, msg, running)
            tg.start_soon(pause_saved_goal, cfg, msg, running, saved, lambda: False)

    runner = _live(fake)
    texts = await _chat(runner, act)
    assert fake.requests("thread/goal/set") == [PAUSE] and not saved_chat.paused
    assert sum("goal is paused" in t for t in [*texts, *_ex._texts(replies)]) == 1
