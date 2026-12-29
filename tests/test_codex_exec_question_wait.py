"""#1933: ``codex exec`` that only waits for an answer nobody can give.

Exec takes no answer while it works. With its sleep tool off (#1882), Codex
waits with a timer in its code tool instead. The traces are codex-cli 0.180.0's
events (seconds, then the item), from real ``codex exec`` runs.
"""

from __future__ import annotations

import json
import signal
import time
from pathlib import Path
from typing import Any

import anyio
import pytest
from structlog.testing import capture_logs

from tests.test_codex_exec_goal import (
    COMMAND,
    STARTED,
    THREAD,
    TURN,
    _alive,
    _codex,
    _done,
    _events,
    _msg,
)
from untether.model import CompletedEvent, TurnEvent
from untether.runners import codex as codex_mod
from untether.runners.codex import CodexRunner, _QuestionWait
from untether.schemas import codex as codex_schema

ASK = ("done", {"type": "tool_call", "tool": "request_user_input_async"})


def _cell(phase: str, tool: str = "exec") -> tuple[str, dict[str, Any]]:
    return (phase, {"type": "tool_call", "tool": tool})


def _agent(phase: str, tool: str) -> tuple[str, dict[str, Any]]:
    status = "completed" if phase == "done" else "in_progress"
    return (phase, {"type": "collab_tool_call", "tool": tool, "status": status})


def _command(phase: str) -> tuple[str, dict[str, Any]]:
    running = {"aggregated_output": "", "exit_code": None, "status": "in_progress"}
    item = {"type": "command_execution", "id": "cmd", "command": "make", **running}
    if phase == "done":
        item |= {"exit_code": 0, "status": "completed"}
    return (phase, item)


AGENT_DONE = ("done", {"type": "sub_agent_activity", "kind": "completed"})
SAID = ("done", {"type": "agent_message", "text": "I'll wait for your answer."})


PLAN = ("start", {"type": "todo_list", "items": []})  # completes with the turn


def _item_event(phase: str, item: dict[str, Any]) -> dict[str, Any]:
    kind = {"start": "item.started", "done": "item.completed"}[phase]
    return {"type": kind, "item": {"id": "x", **item}}


def _ended_at(
    trace: list[tuple[float, Any]], until: float, *, answered: bool = False
) -> float | None:
    """When the run would be ended, or None if it's left alone until *until*."""
    wait = _QuestionWait()

    def due(now: float) -> float | None:
        left = wait.left(
            now,
            idle_s=CodexRunner._QUESTION_WAIT_S,
            long_s=CodexRunner._QUESTION_WAIT_LONG_S,
            answered=answered,
        )
        return None if left is None else now + max(left, 0.0)

    ends = None
    for at, (phase, item) in trace:
        if ends is not None and ends <= at:
            return ends
        event: Any = codex_schema.decode_event(json.dumps(_item_event(phase, item)))
        wait.note(event.item, started=phase == "start", now=at)
        ends = due(at)
    return ends if ends is not None and ends <= until else None


@pytest.mark.parametrize(
    ("trace", "ended"),
    [
        pytest.param(
            [(6.5, ASK), (9.8, _cell("start")), (11.0, _cell("done"))]
            + [(15.4, _cell("start")), (46.5, _cell("done"))]
            + [(t, _cell("done", "wait")) for t in (60.2, 74.9, 89.1)],
            29.2,
            id="one-long-timer",
        ),
        pytest.param(
            [(8.8, ASK), (9.0, SAID), (13.1, _cell("start")), (13.4, _cell("done"))]
            + [(17.0, _cell("start")), (32.0, _cell("done"))]
            + [(35.8, _cell("start")), (66.8, _cell("done"))],
            31.7,
            id="several-timers",
        ),
        pytest.param(
            [(5.0, ASK), (8.0, _cell("start")), (9.0, _cell("done"))]
            + [(t, _cell("done", "wait")) for t in (24.0, 41.0, 60.0)],
            24.0,
            id="a-cell-that-yields-at-once",
        ),
        pytest.param(
            [(3.0, PLAN), (5.2, ASK), (15.7, _agent("start", "wait"))],
            30.7,
            id="no-agent-to-wait",
        ),
        pytest.param(
            [(5.3, _agent("done", "spawn_agent")), (8.8, _agent("start", "wait"))]
            + [(10.0, AGENT_DONE), (10.0, _agent("done", "wait"))]
            + [(13.1, ASK), (15.5, _agent("start", "wait"))],
            30.5,
            id="the-agent-is-done",
        ),
        pytest.param(
            [(5.8, ASK), (8.8, _cell("start", "sleep"))], 23.8, id="sleep-tool-left-on"
        ),
        pytest.param(
            [(5.0, ASK), (6.0, _cell("start")), (7.0, _command("start"))]
            + [(9.0, _command("done")), (10.0, _cell("done"))]
            + [(15.0, _cell("start"))],
            89.0,
            id="worked-on-first",
        ),
        pytest.param(
            [(13.5, ASK), (18.8, _cell("start")), (20.4, _cell("done"))],
            93.8,
            id="one-long-wait-that-is-not-announced",
        ),
        pytest.param(
            [(5.9, ASK), (9.5, _cell("start")), (9.9, _command("done"))]
            + [(9.9, _cell("done")), (14.4, _cell("start")), (45.4, _cell("done"))],
            89.4,
            id="then-one-long-wait-after-a-command",
        ),
        pytest.param(
            [(4.0, _command("start")), (5.0, ASK), (6.0, _cell("start"))]
            + [(7.2, _cell("done")), (30.0, _command("done"))],
            105.0,
            id="a-command-ends-during-the-long-wait",
        ),
        pytest.param(
            [(5.0, ASK), (6.0, _command("start")), (6.2, _command("done"))]
            + [(9.0, _agent("start", "wait"))],
            24.0,
            id="no-agent-to-wait-for-after-a-command",
        ),
    ],
)
def test_1933_waiting_for_the_answer_is_ended(
    trace: list[tuple[float, Any]], ended: float
) -> None:
    assert _ended_at(trace, 3600) == pytest.approx(ended)


@pytest.mark.parametrize(
    "trace",
    [
        pytest.param([(5.0, _cell("start"))], id="nothing-asked"),
        pytest.param([(5.0, ASK)], id="thinking"),
        pytest.param(
            [(4.0, _agent("done", "spawn_agent")), (5.0, ASK)]
            + [(6.0, _agent("start", "wait")), (30.0, AGENT_DONE)]
            + [(30.0, _agent("done", "wait"))],
            id="writing-after-the-agent-is-done",
        ),
        pytest.param(
            [(5.0, ASK), (6.0, _cell("start")), (8.0, _cell("done"))]
            + [(9.0, _command("start")), (9.5, _command("done"))],
            id="writing-after-another-step",
        ),
        pytest.param(
            # A 900-word answer: 51 s without an event.
            [(10.4, ASK), (15.0, _cell("start")), (15.5, _cell("done"))]
            + [(66.7, SAID)],
            id="writing-after-a-cell",
        ),
        pytest.param(
            [(5.5, _command("start")), (8.6, ASK)]
            + [(12.0, _cell("start")), (17.2, _cell("done"))]
            + [(21.2, _cell("start")), (300.0, _cell("done"))]
            + [(303.0, _cell("start"))],
            id="a-command-still-runs",
        ),
        pytest.param(
            [(5.0, ASK), (6.0, _cell("start")), (6.2, _command("start"))],
            id="a-command-after-the-question",
        ),
        pytest.param(
            [(6.5, _agent("done", "spawn_agent")), (9.3, ASK)]
            + [(12.2, _agent("start", "wait"))],
            id="an-agent-still-works",
        ),
        pytest.param(
            [(5.0, ASK)]
            + [
                (t + dt, event)
                for t in range(10, 600, 70)
                for dt, event in (
                    (0.0, _cell("start")),
                    (0.3, _command("start")),
                    (2.0, _command("done")),
                    (2.1, _cell("done")),
                    (5.0, _cell("start")),
                    (65.0, _cell("done")),
                )
            ]
            + [(642.0, _command("start"))],
            id="looks-at-something-each-minute",
        ),
    ],
)
def test_1933_work_is_left_alone(trace: list[tuple[float, Any]]) -> None:
    assert _ended_at(trace, 3600) is None


def test_1933_a_queued_answer_ends_the_wait_sooner() -> None:
    trace = [(5.0, ASK), (6.0, _command("start")), (6.2, _command("done"))]
    trace.append((9.0, _cell("start")))
    assert _ended_at(trace, 3600) == pytest.approx(84.0)
    assert _ended_at(trace, 3600, answered=True) == pytest.approx(24.0)
    trace.insert(1, (5.5, _agent("done", "spawn_agent")))
    assert _ended_at(trace, 3600, answered=True) is None


QUESTION = [_msg("Which gem?\n- opal\n- ruby"), _item_event(*ASK)]
TIMER = _item_event(*_cell("start"))


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(CodexRunner, "_QUESTION_WAIT_S", 0.5)
    monkeypatch.setattr(CodexRunner, "_KILL_ESCALATION_S", 1.0)


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["final_answer", "commentary"])
@pytest.mark.parametrize("stubborn", [False, True])
async def test_1933_the_run_ends_with_the_question(
    tmp_path: Path, quick: None, stubborn: bool, phase: str
) -> None:
    """Once, with the question as its answer; Codex is gone when it's over,
    also one that closes its output on SIGTERM and stays."""
    asked = _msg("Which gem?\n- opal\n- ruby")
    asked["item"]["phase"] = phase
    codex = _codex(tmp_path, STARTED, TURN, asked, QUESTION[1], TIMER, 60)
    if stubborn:
        script = Path(codex.codex_cmd)
        script.write_text(
            script.read_text().replace(
                "sys.stdin.read()",
                "import os, signal\n"
                "signal.signal(signal.SIGTERM, lambda *_: os.close(1))\n"
                "sys.stdin.read()",
            )
        )
    before = time.monotonic()
    with capture_logs() as logs:
        events = await _events(codex)
    assert time.monotonic() - before < 15
    (final,) = [evt for evt in events if isinstance(evt, CompletedEvent)]
    assert final is events[-1]
    assert final.ok and final.answer == "Which gem?\n- opal\n- ruby"
    assert final.resume is not None
    (line,) = [x for x in logs if x["event"] == "codex.exec.question_wait_ended"]
    assert not _alive(line["pid"])
    (gone,) = [x for x in logs if x["event"] == "subprocess.exit"]
    assert gone["rc"] == -(signal.SIGKILL if stubborn else signal.SIGTERM)


@pytest.mark.anyio
async def test_1933_an_answer_queued_during_the_wait_ends_it(
    tmp_path: Path, quick: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex worked on something, so it had the longer limit."""
    asked: list[str] = []

    def waiting(token: Any) -> bool:
        asked.append(token.value)
        return len(asked) > 2

    monkeypatch.setattr(codex_mod, "MESSAGE_WAITING", waiting)
    monkeypatch.setattr(CodexRunner, "_QUESTION_WAIT_POLL_S", 0.3)
    codex = _codex(tmp_path, STARTED, TURN, *QUESTION, COMMAND, TIMER, 60)
    with anyio.fail_after(15):
        final = (await _events(codex))[-1]
    assert isinstance(final, CompletedEvent) and final.answer.startswith("Which gem?")
    assert set(asked) == {THREAD}


@pytest.mark.anyio
async def test_1933_a_goal_turn_ends_with_the_question(
    tmp_path: Path, quick: None
) -> None:
    codex = _codex(
        tmp_path,
        *(STARTED, TURN, _msg("ONE"), _done(5, 1)),
        *(TURN, *QUESTION, TIMER, 60),
    )
    events = await _events(codex)
    assert [e.answer for e in events if isinstance(e, CompletedEvent)] == ["ONE"]
    last = events[-1]
    assert isinstance(last, TurnEvent) and last.phase == "completed" and last.ok
    assert last.answer.startswith("Which gem?")


@pytest.mark.anyio
async def test_1933_a_command_after_the_question_may_finish(
    tmp_path: Path, quick: None
) -> None:
    running = _item_event(*_command("start"))
    codex = _codex(
        tmp_path,
        *(STARTED, TURN, *QUESTION, TIMER, running, 2.5),
        *(_item_event(*_command("done")), _msg("Built."), _done(5, 1)),
    )
    final = (await _events(codex))[-1]
    assert isinstance(final, CompletedEvent)
    assert final.answer == "Which gem?\n- opal\n- ruby\n\nBuilt."
