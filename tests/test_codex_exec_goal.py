"""#1746: ``codex exec`` keeps starting turns while a goal is active.

A stand-in ``codex`` prints the exec JSONL (shape and usage figures from a
codex-cli 0.179.0 goal run: each turn ends with its own ``turn.completed``,
the first carrying the thread's total, later ones their own use). Turn 1 is
the run's ``CompletedEvent``; every later turn is a ``TurnEvent`` segment.
"""

from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import pytest
from structlog.testing import capture_logs

from tests.telegram_fakes import FakeTransport
from untether.markdown import MarkdownPresenter
from untether.model import (
    ActionEvent,
    CompletedEvent,
    ResumeToken,
    StartedEvent,
    TurnEvent,
)
from untether.runner_bridge import (
    ExecBridgeConfig,
    IncomingMessage,
    RunningTask,
    handle_message,
)
from untether.runners.codex import CodexRunner

THREAD = "0199a213-81c0-7800-8aa1-bbab2a035a53"


def _msg(text: str) -> dict[str, Any]:
    return {
        "type": "item.completed",
        "item": {"id": f"m-{text}", "type": "agent_message", "text": text},
    }


def _done(tokens_in: int, tokens_out: int, cached: int = 0) -> dict[str, Any]:
    return {
        "type": "turn.completed",
        "usage": {
            "input_tokens": tokens_in,
            "cached_input_tokens": cached,
            "output_tokens": tokens_out,
            "reasoning_output_tokens": 0,
        },
    }


STARTED = {"type": "thread.started", "thread_id": THREAD}
TURN = {"type": "turn.started"}
COMMAND = {
    "type": "item.completed",
    "item": {
        "id": "c1",
        "type": "command_execution",
        "command": "ls",
        "aggregated_output": "",
        "exit_code": 0,
        "status": "completed",
    },
}
ONE = [STARTED, TURN, _msg("ONE"), _done(36177, 20, 30000)]
TWO = [TURN, COMMAND, _msg("TWO"), _done(35742, 30, 31000)]


def _codex(tmp_path: Path, *steps: Any, tail: str = "") -> CodexRunner:
    """A fake ``codex``: a dict is printed as a line, a number is slept."""
    script = tmp_path / "codex"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, subprocess, sys, time\n"
        "sys.stdin.read()\n"
        f"for step in json.loads({json.dumps(json.dumps(steps))}):\n"
        "    if isinstance(step, dict):\n"
        "        print(json.dumps(step), flush=True)\n"
        "    else:\n"
        "        time.sleep(step)\n"
        f"{tail}\n"
    )
    script.chmod(0o755)
    return CodexRunner(codex_cmd=str(script), extra_args=[])


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def _events(runner: CodexRunner, resume: ResumeToken | None = None) -> list[Any]:
    return [evt async for evt in runner.run("go", resume)]


@pytest.mark.anyio
async def test_a_goals_later_turn_is_a_turn_segment(tmp_path: Path) -> None:
    events = await _events(_codex(tmp_path, *ONE, *TWO))
    assert isinstance(events[0], StartedEvent)
    completed = [e for e in events if isinstance(e, CompletedEvent)]
    assert [(c.ok, c.answer) for c in completed] == [(True, "ONE")]
    after = events[events.index(completed[0]) + 1 :]
    assert [type(e) for e in after] == [TurnEvent, ActionEvent, TurnEvent]
    opened, _, closed = after
    assert (opened.phase, opened.turn, opened.reason) == ("started", 2, "unknown")
    assert (closed.phase, closed.turn, closed.ok, closed.answer) == (
        "completed",
        2,
        True,
        "TWO",
    )
    assert closed.resume == ResumeToken(engine="codex", value=THREAD)


@pytest.mark.anyio
async def test_usage_is_the_thread_total_on_every_turn(tmp_path: Path) -> None:
    """``usage_scope`` says thread totals: a later turn's own use is added to
    what came before, so the next run's subtraction starts from the truth."""
    events = await _events(_codex(tmp_path, *ONE, *TWO))
    first = next(e for e in events if isinstance(e, CompletedEvent))
    last = events[-1]
    assert first.usage["input_tokens"] == 36177
    assert last.usage["input_tokens"] == 36177 + 35742
    assert last.usage["cached_input_tokens"] == 61000
    assert last.usage["output_tokens"] == 50


@pytest.mark.anyio
async def test_a_failed_or_unfinished_goal_turn_closes_with_its_error(
    tmp_path: Path,
) -> None:
    failed = {"type": "turn.failed", "error": {"message": "limit"}}
    events = await _events(
        _codex(tmp_path, *ONE, TURN, _msg("half"), failed, tail="sys.exit(1)")
    )
    assert (events[-1].phase, events[-1].ok, events[-1].error) == (
        "completed",
        False,
        "limit",
    )
    events = await _events(
        _codex(tmp_path, *ONE, TURN, _msg("half"), tail="sys.exit(1)")
    )
    assert (events[-1].phase, events[-1].ok) == ("completed", False)
    assert events[-1].error == "codex exec exited before the turn finished"


@pytest.mark.anyio
async def test_lines_between_and_after_turns_are_dropped(tmp_path: Path) -> None:
    warning = {
        "type": "item.completed",
        "item": {
            "id": "w",
            "type": "error",
            "message": "Timed out waiting for the next goal turn to start.",
        },
    }
    with capture_logs() as logs:
        events = await _events(_codex(tmp_path, *ONE, warning, _msg("late")))
    assert isinstance(events[-1], CompletedEvent)
    assert any(e["event"] == "codex.exec.warning_after_turn" for e in logs)


@pytest.mark.anyio
async def test_turns_finished_while_the_first_answer_is_sent_are_kept(
    tmp_path: Path,
) -> None:
    """The consumer pauses at the first answer (its Telegram send) for longer
    than the post-exit drain; Codex finishes the goal and exits meanwhile."""
    runner = _codex(tmp_path, *ONE, *TWO)
    runner._POST_EXIT_DRAIN_SECONDS = 0.1
    events = []
    with capture_logs() as logs:
        async for evt in runner.run("go", None):
            events.append(evt)
            if isinstance(evt, CompletedEvent):
                await anyio.sleep(1.2)
    assert events[-1].answer == "TWO"
    # Nothing held stdout, so nothing says so.
    assert not any(e["event"] == "subprocess.stdout_held_after_exit" for e in logs)


@pytest.mark.anyio
async def test_one_turn_run_is_as_prompt_as_before(tmp_path: Path) -> None:
    """The answer goes out on ``turn.completed``, not at process exit, and
    the bridge sees no live session."""
    runner = _codex(tmp_path, *ONE, 1.0)
    at: dict[str, float] = {}
    async for evt in runner.run("go", None):
        if isinstance(evt, CompletedEvent):
            at["answer"] = time.monotonic()
    at["end"] = time.monotonic()
    assert 0.8 < at["end"] - at["answer"] < 1.6
    assert runner.current_stream.engine_state is None


@pytest.mark.anyio
async def test_a_child_holding_stdout_cannot_block_the_run(tmp_path: Path) -> None:
    """#505: the process has gone but a grandchild kept its stdout."""
    runner = _codex(
        tmp_path,
        *ONE,
        tail="subprocess.Popen(['sleep', '30'], start_new_session=True)",
    )
    runner._POST_EXIT_DRAIN_SECONDS = 0.1
    with anyio.fail_after(10):
        events = await _events(runner)
    assert isinstance(events[-1], CompletedEvent)


@pytest.mark.anyio
@pytest.mark.parametrize("pause", [1.0, 2.0])
async def test_a_held_stdout_ends_a_run_whose_answer_was_read_late(
    tmp_path: Path, pause: float
) -> None:
    """Codex has already exited when the consumer, busy with an earlier event,
    gets to ``turn.completed``: within the grace wait, and after it."""
    runner = _codex(
        tmp_path,
        *ONE,
        tail="subprocess.Popen(['sleep', '30'], start_new_session=True)",
    )
    runner._WATCHDOG_POLL_SECONDS = 0.05
    runner._WATCHDOG_GRACE_SECONDS = 1.5
    runner._POST_EXIT_DRAIN_SECONDS = 0.1
    events = []
    with anyio.fail_after(8):
        async for evt in runner.run("go", None):
            events.append(evt)
            if isinstance(evt, StartedEvent):
                await anyio.sleep(pause)
    assert events[-1].answer == "ONE"


@pytest.mark.anyio
async def test_a_slow_consumer_makes_codex_wait_and_loses_nothing(
    tmp_path: Path,
) -> None:
    """Past the read-ahead limit Codex's own writes block, so our memory
    doesn't grow. Every line still arrives, also those left in the pipe by a
    Codex that has exited while the reader was paused."""
    written = tmp_path / "written"
    written.touch()
    count, size = 600, 2000
    runner = _codex(
        tmp_path,
        STARTED,
        TURN,
        tail=(
            f"for n in range({count}):\n"
            "    print(json.dumps({'type': 'item.completed', 'item': {'id': str(n), "
            "'type': 'command_execution', 'command': str(n), 'aggregated_output': "
            f"'x' * {size}, 'exit_code': 0, 'status': 'completed'}}}}), flush=True)\n"
            f"    open({str(written)!r}, 'a').write('.')\n"
            f"for step in json.loads({json.dumps(json.dumps(ONE[2:]))}):\n"
            "    print(json.dumps(step), flush=True)\n"
        ),
    )
    runner._READ_AHEAD_BYTES = 100_000
    runner._WATCHDOG_POLL_SECONDS = 0.05
    runner._WATCHDOG_GRACE_SECONDS = 0.1
    runner._POST_EXIT_DRAIN_SECONDS = 0.1
    runner._DEAD_NO_RESULT_SECONDS = 0.2
    seen: list[str] = []
    answer = None
    with capture_logs() as logs, anyio.fail_after(30):
        async for evt in runner.run("go", None):
            if isinstance(evt, StartedEvent):
                # Until Codex has written nothing more for a while.
                before, now = -1, 0
                while now != before or not now:
                    await anyio.sleep(0.5)
                    before, now = now, len(written.read_text())
                assert 0 < now < count  # it is blocked, not finished
            elif isinstance(evt, ActionEvent) and evt.action.kind == "command":
                seen.append(evt.action.id)
                if len(seen) == count - 60:
                    # Codex can write the rest and exit: the reader is paused.
                    with anyio.fail_after(10):
                        while _alive(runner.last_pid):
                            await anyio.sleep(0.02)
                    assert runner.current_stream.stdout_paused
                    await anyio.sleep(1.0)
            elif isinstance(evt, CompletedEvent):
                answer = evt.answer
    assert seen == [str(n) for n in range(count)]
    assert answer == "ONE"
    assert not {e["event"] for e in logs} & {
        "subprocess.killed_orphan_group",
        "subprocess.stdout_held_after_exit",
    }


# --- through the bridge ------------------------------------------------------


def _bridge(
    runner: CodexRunner,
) -> tuple[FakeTransport, ExecBridgeConfig, dict[Any, RunningTask]]:
    transport = FakeTransport()
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    return transport, cfg, {}


def _texts(transport: FakeTransport) -> list[str]:
    return [c["message"].text for c in transport.send_calls]


@pytest.mark.anyio
async def test_both_answers_reach_the_chat(tmp_path: Path) -> None:
    runner = _codex(tmp_path, *ONE, *TWO)
    transport, cfg, running = _bridge(runner)
    with capture_logs() as logs:
        await handle_message(
            cfg,
            runner=runner,
            incoming=IncomingMessage(channel_id=123, message_id=10, text="set a goal"),
            resume_token=None,
            running_tasks=running,
        )
    finals = [t for t in _texts(transport) if "ONE" in t or "TWO" in t]
    assert len(finals) == 2 and "ONE" in finals[0] and "TWO" in finals[1]
    # Each final shows its own turn's tokens, not the thread's running total.
    assert "36.2k/20" in finals[0] and "35.7k/30" in finals[1]
    assert "Codex continued" in finals[1]  # #1791
    second = next(c for c in transport.send_calls if "TWO" in c["message"].text)
    assert second["options"].reply_to.message_id == 10
    assert second["options"].notify is True
    (summary,) = [e for e in logs if e["event"] == "session.summary"]
    assert summary["ok"] is True and summary["followup_turns"] == 1
    assert not running


@pytest.mark.anyio
async def test_cancel_during_a_goal_turn_stops_codex(tmp_path: Path) -> None:
    runner = _codex(tmp_path, *ONE, TURN, COMMAND, 60)
    transport, cfg, running = _bridge(runner)

    async def cancel() -> None:
        while not any("ONE" in t for t in _texts(transport)):
            await anyio.sleep(0.02)
        while not getattr(runner.current_stream.engine_state, "turn_open", False):
            await anyio.sleep(0.02)
        for task in list(running.values()):
            task.cancel_requested.set()

    with anyio.fail_after(20):
        async with anyio.create_task_group() as tg:
            tg.start_soon(cancel)
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(channel_id=123, message_id=10, text="goal"),
                resume_token=None,
                running_tasks=running,
            )
    texts = [
        *_texts(transport),
        *(c["message"].text for c in transport.edit_calls),
    ]
    assert any("cancelled" in t for t in texts)
    assert sum("ONE" in t for t in _texts(transport)) == 1
    with pytest.raises(ProcessLookupError):
        os.kill(runner.last_pid, 0)


@pytest.mark.anyio
@pytest.mark.parametrize("turn_two", ["running", "not started"])
async def test_cancel_while_the_first_answer_is_sent_stops_the_goal(
    tmp_path: Path, turn_two: str
) -> None:
    """The bridge hasn't seen turn 2 yet, because it is still sending ONE.
    Codex must stop at once, not when that send ends."""
    from tests.telegram_fakes import make_cfg
    from tests.test_telegram_bridge import _plain_cancel_msg
    from untether.telegram.commands.cancel import handle_cancel

    started = tmp_path / "turn-2-started"
    runner = _codex(
        tmp_path,
        *ONE,
        *([] if turn_two == "running" else [1.5]),
        tail=(
            "print(json.dumps({'type': 'turn.started'}), flush=True)\n"
            f"open({str(started)!r}, 'w').close()\n"
            "time.sleep(60)"
        ),
    )
    sending, release = anyio.Event(), anyio.Event()

    class SlowTransport(FakeTransport):
        async def send(self, *, channel_id, message, options=None):
            if "ONE" in message.text:
                sending.set()
                await release.wait()
            return await super().send(
                channel_id=channel_id, message=message, options=options
            )

    transport, replies = SlowTransport(), FakeTransport()
    _, cfg, running = _bridge(runner)
    cfg = replace(cfg, transport=transport)

    async def cancel() -> None:
        await sending.wait()
        while turn_two == "running" and not started.exists():
            await anyio.sleep(0.02)
        assert runner.current_stream.engine_state is None  # not seen yet
        await handle_cancel(make_cfg(replies), _plain_cancel_msg(), running)
        assert all(task.cancel_requested.is_set() for task in running.values())
        with anyio.fail_after(5):
            while _alive(runner.last_pid):
                await anyio.sleep(0.02)
        release.set()

    with anyio.fail_after(20):
        async with anyio.create_task_group() as tg:
            tg.start_soon(cancel)
            await handle_message(
                cfg,
                runner=runner,
                incoming=IncomingMessage(channel_id=123, message_id=10, text="goal"),
                resume_token=None,
                running_tasks=running,
            )
    assert started.exists() is (turn_two == "running")
    assert sum("ONE" in t for t in _texts(transport)) == 1  # still delivered
    assert not running
    # Turn 2 never had a card, so /cancel's own reply has to say it.
    (said,) = _texts(replies)
    assert said.startswith("stopped Codex")
