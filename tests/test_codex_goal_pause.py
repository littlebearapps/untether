"""#1980, #1981: a Codex goal is paused when the person stops the run, and when
the chat goes to a stricter mode while it works. Codex keeps the goal with the
thread and would otherwise go on with it at the next resume, or turn by turn in
the old mode. App-server against the fake of ``test_codex_app_server_runner``,
exec against the one of ``test_codex_exec_goal``; recorded on codex-cli 0.180.0.
"""

from __future__ import annotations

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
from tests.telegram_fakes import _empty_projects, _make_router
from tests.test_codex_app_server_runner import THREAD, Fake
from tests.test_prespawn_guard_coverage import _guard_settings
from untether import arrival_mode
from untether.model import ResumeToken
from untether.runner_bridge import IncomingMessage, handle_message
from untether.runners import codex_app_server as gate
from untether.runners import codex_reads
from untether.runners.codex import CodexRunner
from untether.runners.codex_reads import CodexReadError
from untether.runners.run_options import EngineRunOptions, apply_run_options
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
    begun = tmp_path / "begun"
    runner = _ex._codex(
        tmp_path,
        *_ex.ONE,
        _ex.TURN,
        tail=f"open({str(begun)!r}, 'w').close()\ntime.sleep(60)",
    )
    transport = _SlowTransport("ONE")

    async def pause(_runner: Any, _thread_id: str) -> bool | None:
        raise CodexReadError("prespawn_blocked")

    monkeypatch.setattr(codex_reads, "pause_goal", pause)

    async def act(_transport: Any, running: dict[Any, Any]) -> None:
        await transport.sending.wait()
        while not begun.exists():
            await anyio.sleep(0.01)
        await anyio.sleep(0.2)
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
