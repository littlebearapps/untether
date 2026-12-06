"""#1313: the subprocess liveness check re-arms for every live turn.

A live runner (Claude control channel, Codex app-server) keeps its process
after the first result, so ``did_emit_completed`` stays True for every later
turn. The watchdog used to gate on it alone, which switched the
``subprocess.liveness_stall`` WARN and ``stall_auto_kill`` off for all of
them. These drive ``_subprocess_watchdog`` against a real sleeping process
with the engines' own state objects as ``engine_state``.
"""

from __future__ import annotations

import sys
import time
from typing import Any

import anyio
import pytest
from structlog.testing import capture_logs

from untether.logging import get_logger
from untether.model import ResumeToken
from untether.runner import JsonlStreamState
from untether.runners import codex_app_server as cas_runner
from untether.runners.claude import ClaudeRunner, ClaudeStreamState
from untether.utils import proc_diag
from untether.utils import subprocess as subprocess_utils

TIMEOUT_S = 0.3
POLL_S = 0.02


def _claude() -> tuple[Any, Any]:
    state = ClaudeStreamState()
    state.live_mode = True
    state.completed_turns = 1
    state.turn_open = False  # the first result closed it
    return ClaudeRunner(claude_cmd="claude"), state


def _codex() -> tuple[Any, Any]:
    runner = cas_runner.CodexAppServerRunner(codex_cmd="codex", extra_args=[])
    state = runner.new_state("p", None)
    state.live_mode = True
    state.completed_turns = 1
    state.turn_open = False
    return runner, state


ENGINES = [pytest.param(_claude, id="claude"), pytest.param(_codex, id="codex")]


@pytest.fixture
def kills(monkeypatch) -> list[int]:
    """Constant diag (alive, zero TCP, zero CPU growth) and a recorded kill."""
    calls: list[int] = []
    monkeypatch.setattr(
        proc_diag,
        "collect_proc_diag",
        lambda pid: proc_diag.ProcessDiag(
            pid=pid, alive=True, cpu_utime=0, cpu_stime=0, tcp_established=0
        ),
    )
    monkeypatch.setattr(
        subprocess_utils, "signal_pid_group", lambda pid, sig: calls.append(pid)
    )
    return calls


async def _drive(
    runner: Any, state: Any, steps, *, auto_kill: bool, live: bool = True
) -> Any:
    """Run the watchdog on a stream past its first result, applying
    ``steps`` (``(seconds_to_wait, mutate)``) in order."""
    runner._LIVENESS_TIMEOUT_SECONDS = TIMEOUT_S
    runner._WATCHDOG_POLL_SECONDS = POLL_S
    runner._stall_auto_kill = auto_kill
    stream = JsonlStreamState(expected_session=ResumeToken(engine="x", value="s"))
    stream.followup_turns = live
    stream.did_emit_completed = True
    stream.engine_state = state
    stream.last_stdout_at = time.monotonic()
    proc = await anyio.open_process(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=None,
        stdout=None,
        stderr=None,
    )
    reader_done = anyio.Event()
    try:
        with anyio.fail_after(10):
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    runner._subprocess_watchdog,
                    proc,
                    stream,
                    reader_done,
                    get_logger("test_1313"),
                    proc.pid,
                )
                for wait_s, mutate in steps:
                    await anyio.sleep(wait_s)
                    mutate(stream)
                reader_done.set()
    finally:
        proc.kill()
        await proc.wait()
    return stream


def _open(stream: JsonlStreamState) -> None:
    stream.engine_state.turn_open = True


def _close(stream: JsonlStreamState) -> None:
    stream.engine_state.turn_open = False
    stream.last_stdout_at = time.monotonic()


def _noop(stream: JsonlStreamState) -> None:
    return None


def _stalls(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in logs if r.get("event") == "subprocess.liveness_stall"]


@pytest.mark.anyio
@pytest.mark.parametrize("make", ENGINES)
async def test_idle_warm_session_between_turns_is_not_a_stall(make, kills) -> None:
    runner, state = make()
    with capture_logs() as logs:
        stream = await _drive(runner, state, [(TIMEOUT_S * 4, _noop)], auto_kill=True)
    assert _stalls(logs) == []
    assert stream.liveness_stalls == 0
    assert kills == []


@pytest.mark.anyio
@pytest.mark.parametrize("make", ENGINES)
async def test_stalled_second_turn_warns_and_auto_kills(make, kills) -> None:
    runner, state = make()
    with capture_logs() as logs:
        stream = await _drive(
            runner,
            state,
            # Idle past the timeout between turns, then a turn opens with no
            # stdout: idle counts from the turn's start, not the old frame.
            [(TIMEOUT_S * 2, _open), (TIMEOUT_S * 0.5, _noop)],
            auto_kill=True,
        )
        early = list(_stalls(logs))
    assert early == []  # not at the moment the turn opened
    assert stream.liveness_stalls == 0

    runner, state = make()
    with capture_logs() as logs:
        stream = await _drive(
            runner,
            state,
            [(TIMEOUT_S * 2, _open), (TIMEOUT_S * 3, _noop)],
            auto_kill=True,
        )
    assert len(_stalls(logs)) == 1
    assert stream.liveness_stalls == 1
    assert len(kills) == 1
    assert any(r.get("event") == "subprocess.liveness_kill" for r in logs)


@pytest.mark.anyio
@pytest.mark.parametrize("make", ENGINES)
async def test_stalled_second_turn_without_auto_kill_only_warns(make, kills) -> None:
    runner, state = make()
    with capture_logs() as logs:
        stream = await _drive(
            runner, state, [(0.05, _open), (TIMEOUT_S * 3, _noop)], auto_kill=False
        )
    assert len(_stalls(logs)) == 1
    assert stream.liveness_stalls == 1
    assert kills == []


@pytest.mark.anyio
@pytest.mark.parametrize("make", ENGINES)
async def test_each_live_turn_gets_one_warning(make, kills) -> None:
    runner, state = make()
    with capture_logs() as logs:
        stream = await _drive(
            runner,
            state,
            [
                (0.05, _open),
                (TIMEOUT_S * 3, _close),  # turn 2 stalled, then ended
                (0.1, _open),
                (TIMEOUT_S * 3, _noop),  # turn 3 stalled too
            ],
            auto_kill=False,
        )
    assert len(_stalls(logs)) == 2  # once per turn, never twice in one
    assert stream.liveness_stalls == 2


@pytest.mark.anyio
async def test_non_live_run_after_result_stays_unwatched(kills) -> None:
    """Unchanged: a per-run process past its result is never a stall, even
    if its engine state says a turn is open."""
    runner, state = _codex()
    state.turn_open = True
    with capture_logs() as logs:
        await _drive(
            runner, state, [(TIMEOUT_S * 3, _noop)], auto_kill=True, live=False
        )
    assert _stalls(logs) == []
    assert kills == []


def _next_turn_within_one_poll(stream: JsonlStreamState) -> None:
    """The turn ends and the next opens before the watchdog polls again."""
    stream.engine_state.completed_turns += 1
    stream.last_stdout_at = time.monotonic()


@pytest.mark.anyio
@pytest.mark.parametrize("make", ENGINES)
async def test_turn_reopened_within_one_poll_is_rearmed(make, kills) -> None:
    runner, state = make()
    with capture_logs() as logs:
        stream = await _drive(
            runner,
            state,
            [
                (0.05, _open),
                (TIMEOUT_S * 3, _next_turn_within_one_poll),
                (TIMEOUT_S * 3, _noop),
            ],
            auto_kill=False,
        )
    assert len(_stalls(logs)) == 2
    assert stream.liveness_stalls == 2
