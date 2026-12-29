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
    _bridge,
    _codex,
    _done,
    _events,
    _msg,
    _texts,
)
from untether.model import ActionEvent, CompletedEvent, ResumeToken, TurnEvent
from untether.runner_bridge import IncomingMessage, handle_message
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
THOUGHT = ("done", {"type": "reasoning", "text": "**Comparing the two**"})
QUESTION_TEXT = "Which colour?\n- Red\n- Blue"
# All that a resumed run shows of a question: exec names no tools there.
FINAL = (
    "done",
    {"type": "agent_message", "text": QUESTION_TEXT, "phase": "final_answer"},
)


PLAN = ("start", {"type": "todo_list", "items": []})  # completes with the turn


def _item_event(phase: str, item: dict[str, Any]) -> dict[str, Any]:
    kind = {"start": "item.started", "done": "item.completed"}[phase]
    return {"type": kind, "item": {"id": "x", **item}}


def _ended_at(trace: list[tuple[float, Any]], until: float) -> float | None:
    """When the run would be ended, or None if it's left alone until *until*."""
    wait = _QuestionWait()

    def due(now: float) -> float | None:
        left = wait.left(
            now,
            idle_s=CodexRunner._QUESTION_WAIT_S,
            long_s=CodexRunner._QUESTION_WAIT_LONG_S,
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
            + [(t, _cell("done", "wait")) for t in range(24, 1500, 15)],
            909.0,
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
            914.0,
            id="worked-on-first",
        ),
        pytest.param(
            [(13.5, ASK), (18.8, _cell("start")), (20.4, _cell("done"))],
            920.4,
            id="one-long-wait-that-is-not-announced",
        ),
        pytest.param(
            [(5.9, ASK), (9.5, _cell("start")), (9.9, _command("done"))]
            + [(9.9, _cell("done")), (14.4, _cell("start")), (45.4, _cell("done"))],
            945.4,
            id="then-one-long-wait-after-a-command",
        ),
        pytest.param(
            [(4.0, _command("start")), (5.0, ASK), (6.0, _cell("start"))]
            + [(7.2, _cell("done")), (30.0, _command("done"))],
            930.0,
            id="a-command-ends-during-the-long-wait",
        ),
        pytest.param(
            [(5.0, ASK), (6.0, _command("start")), (6.2, _command("done"))]
            + [(9.0, _agent("start", "wait"))],
            24.0,
            id="no-agent-to-wait-for-after-a-command",
        ),
        pytest.param(
            [(5.0, ASK), (6.0, _cell("start")), (7.2, _cell("done"))]
            + [
                (t + dt, event)
                for t in range(10, 3000, 60)
                for dt, event in ((0.0, SAID), (55.0, _cell("done", "wait")))
            ],
            1025.0,
            id="says-each-minute-that-it-waits",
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
        pytest.param([(5.0, ASK), (600.0, SAID)], id="thinking"),
        pytest.param(
            [(4.0, _agent("done", "spawn_agent")), (5.0, ASK)]
            + [(6.0, _agent("start", "wait")), (30.0, AGENT_DONE)]
            + [(30.0, _agent("done", "wait")), (300.0, SAID)],
            id="writing-after-the-agent-is-done",
        ),
        pytest.param(
            [(5.0, ASK), (6.0, _cell("start")), (8.0, _cell("done"))]
            + [(9.0, _command("start")), (9.5, _command("done")), (300.0, SAID)],
            id="writing-after-another-step",
        ),
        pytest.param(
            # The live trace A1: a story after ``sleep 45``, seen by ``wait``.
            [(5.5, ASK), (9.0, _cell("start")), (9.3, _command("start"))]
            + [(19.0, _cell("done")), (54.55, _command("done"))]
            + [(54.6, _cell("done", "wait")), (165.0, SAID)],
            id="a-story-after-a-polled-command",
        ),
        pytest.param(
            # The longest silence before a step in 7,700 of a week's: 223 s.
            [(5.0, ASK), (6.0, _cell("start")), (7.2, _cell("done"))]
            + [(230.2, _command("start"))],
            id="a-long-think-after-a-cell",
        ),
        pytest.param(
            [(5.0, ASK), (6.0, _cell("start")), (7.2, _cell("done"))]
            + [(25.0, SAID), (50.0, THOUGHT), (240.0, SAID)]
            + [(900.0, _command("start"))],
            id="writes-and-thinks",
        ),
        pytest.param(
            [(5.0, ASK), (6.0, _cell("start")), (7.2, _cell("done"))]
            + [(25.0, SAID), (50.0, THOUGHT), (66.0, _cell("done", "wait"))]
            + [(200.0, _command("start"))],
            id="thinks-then-looks-at-its-cell",
        ),
        pytest.param(
            [(5.0, ASK), (6.0, _cell("start")), (7.2, _cell("done"))]
            + [(30.0, _cell("done", "wait")), (36.0, _command("start"))],
            id="thinks-while-its-cell-ends",
        ),
        pytest.param(
            [(5.0, _command("start")), (6.0, ASK), (9.0, _cell("start"))]
            + [(19.0, _cell("done")), (240.0, _command("done"))]
            + [(240.1, _cell("done", "wait")), (440.0, _command("start"))],
            id="writing-after-a-long-command",
        ),
        pytest.param(
            [(5.0, ASK)]
            + [
                (t + dt, event)
                for t in range(10, 6000, 600)
                for dt, event in (
                    (0.0, _command("start")),
                    (2.0, _command("done")),
                    (5.0, _cell("start")),
                    (595.0, _cell("done")),
                )
            ]
            + [(6010.0, _command("start"))],
            id="looks-at-something-every-ten-minutes",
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
    assert _ended_at(trace, trace[-1][0] + 14) is None


@pytest.mark.parametrize(
    ("trace", "ended"),
    [
        pytest.param(
            [(4.3, FINAL), (8.0, _command("start")), (8.1, _command("done"))],
            908.1,
            id="waits",
        ),
        pytest.param([(4.3, FINAL), (9.0, SAID)], 909.0, id="says-that-it-waits"),
        pytest.param(
            [(4.3, FINAL), (9.0, _agent("start", "wait"))], 24.0, id="no-agent"
        ),
        pytest.param(
            [(4.3, FINAL), (600.0, _command("start"))], None, id="thinks-long"
        ),
        pytest.param(
            [(2.0, _agent("done", "spawn_agent")), (4.3, FINAL)], None, id="an-agent"
        ),
        pytest.param([(4.3, SAID)], None, id="no-question"),
    ],
)
def test_1933_a_resumed_run_shows_only_the_question(
    trace: list[tuple[float, Any]], ended: float | None
) -> None:
    """``codex exec resume`` reports no ``tool_call`` item at all (0.180.0)."""
    found = _ended_at(trace, 3600)
    assert found == (None if ended is None else pytest.approx(ended))


def _is_question_row(evt: Any) -> bool:
    return isinstance(evt, ActionEvent) and evt.action.id == "codex.question"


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
    assert (final.usage or {})["session_notes"] == [codex_mod._QUESTION_WAIT_NOTE]
    (line,) = [x for x in logs if x["event"] == "codex.exec.question_wait_ended"]
    assert not _alive(line["pid"])
    (gone,) = [x for x in logs if x["event"] == "subprocess.exit"]
    assert gone["rc"] == -(signal.SIGKILL if stubborn else signal.SIGTERM)


@pytest.mark.anyio
async def test_1933_a_resumed_run_ends_with_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live trace R2-1. The card has the question soon; the final has it
    also if Codex said something after it."""
    monkeypatch.setattr(CodexRunner, "_QUESTION_WAIT_S", 0.2)
    monkeypatch.setattr(CodexRunner, "_QUESTION_WAIT_LONG_S", 2.5)
    waits = _msg("I'll wait.")
    waits["item"]["phase"] = "final_answer"
    codex = _codex(tmp_path, STARTED, TURN, _item_event(*FINAL), COMMAND, waits, 60)
    with anyio.fail_after(15):
        events = await _events(codex, ResumeToken(engine="codex", value=THREAD))
    (row,) = [e.action.title for e in events if _is_question_row(e)]
    assert row == (
        "❓ Codex asked (reply once it ends, or after /cancel): "
        "Which colour? - Red - Blue I'll wait."
    )
    (final,) = [evt for evt in events if isinstance(evt, CompletedEvent)]
    assert final.ok and final.answer == f"{QUESTION_TEXT}\n\nI'll wait."
    assert (final.usage or {})["session_notes"] == [codex_mod._QUESTION_WAIT_NOTE]


@pytest.mark.anyio
@pytest.mark.parametrize("resumed", [False, True])
async def test_1933_a_question_without_a_question_mark_is_on_the_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resumed: bool
) -> None:
    """In a resumed run, which names no tool, its options show that it's one."""
    monkeypatch.setattr(CodexRunner, "_QUESTION_WAIT_S", 0.2)
    text = "Choose a colour:\n- Red\n- Blue"
    asked = _msg(text)
    asked["item"]["phase"] = "final_answer"
    wait = _msg("I'll wait.")
    wait["item"]["phase"] = "final_answer"
    asks = [asked, wait] if resumed else [asked, _item_event(*ASK)]
    codex = _codex(tmp_path, STARTED, TURN, *asks, COMMAND, 1.5, _done(5, 1))
    resume = ResumeToken(engine="codex", value=THREAD) if resumed else None
    rows = [e.action.title for e in await _events(codex, resume) if _is_question_row(e)]
    assert [row.partition("): ")[2] for row in rows] == [
        "Choose a colour: - Red - Blue" + (" I'll wait." if resumed else "")
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("text", ["Done.", QUESTION_TEXT])
async def test_1933_a_slow_end_of_a_turn_is_not_a_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    """E.g. a Stop hook of the user's after the final answer."""
    monkeypatch.setattr(CodexRunner, "_QUESTION_WAIT_S", 0.2)
    answer = _msg(text)
    answer["item"]["phase"] = "final_answer"
    pause = 1.5 if text == "Done." else 0.3
    codex = _codex(tmp_path, STARTED, TURN, answer, pause, _done(5, 1))
    events = await _events(codex)
    assert events[-1].answer == text and "session_notes" not in events[-1].usage
    assert not any(_is_question_row(evt) for evt in events)


@pytest.mark.anyio
async def test_1933_the_chat_is_told_that_the_run_was_ended(
    tmp_path: Path, quick: None
) -> None:
    runner = _codex(tmp_path, STARTED, TURN, *QUESTION, TIMER, 60)
    transport, cfg, running = _bridge(runner)
    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=1, message_id=1, text="go"),
        resume_token=None,
        running_tasks=running,
    )
    final = _texts(transport)[-1]
    assert "Which gem?" in final and codex_mod._QUESTION_WAIT_NOTE in final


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
