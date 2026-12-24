"""#1774: text is masked before it is cut short.

A key cut in half no longer matches a secret pattern, so masking after the cut
lets the first part through. Each case puts a key across one cut-off.
"""

from typing import Any

import pytest

from tests import test_antigravity_runner as agy
from tests import test_claude_hooks as h
from untether import runner_bridge as rb
from untether.antigravity import gate_server
from untether.events import EventFactory
from untether.interactive import Decision
from untether.model import ActionEvent, TurnEvent
from untether.runner import _stderr_excerpt
from untether.runners import codex, codex_approvals
from untether.runners.antigravity import _BACKGROUND_TITLE_CHARS
from untether.runners.claude import _absorb_injected, live_task_descriptions
from untether.runners.run_options import EngineRunOptions, apply_run_options
from untether.schemas import codex_app_server as cas
from untether.telegram.commands.threads import (
    _THREAD_REGISTRY,
    _format_thread_detail,
    _format_thread_list,
)

KEY = "sk-ant-api03-" + "A" * 40


def _across(limit: int) -> str:
    """Text whose key starts 12 characters before *limit*."""
    return "x" * (limit - 13) + " " + KEY


def _shows_no_key(text: Any) -> None:
    assert "sk-ant" not in str(text)


def test_stderr_excerpt() -> None:
    _shows_no_key(_stderr_excerpt([_across(300)]))


def test_steer_row() -> None:
    rows = EventFactory(engine="codex").steer_received(
        action_id="s", text=_across(80), command_uuid="u"
    )
    _shows_no_key(rows)


def test_agy_answer_row() -> None:
    title = gate_server._answer_title(Decision(True, "answer", answer=_across(80)))
    assert title.startswith("❓ answered: x")
    _shows_no_key(title)


def test_codex_argv_error() -> None:
    line = codex._clap_argv_error_line(["error: invalid value " + _across(178)])
    assert line is not None
    _shows_no_key(line)


@pytest.mark.parametrize(
    "action",
    [
        {"type": "command", "command": _across(60)},
        {"type": "execve", "argv": ["x" * 47, KEY]},
    ],
)
def test_codex_auto_review_row(action: dict[str, Any]) -> None:
    review = {"status": "denied", "rationale": _across(200)}
    params = {"reviewId": "r", "action": action, "review": review}
    _shows_no_key(codex_approvals.review_row("started", params))
    _shows_no_key(codex_approvals.review_row("completed", params))


def test_codex_answered_row_is_masked_but_the_card_is_not() -> None:
    params = cas.decode_request(
        codex_approvals.COMMAND_APPROVAL,
        {"threadId": "t", "itemId": "i", "command": _across(60)},
    )
    card = codex_approvals.build_card(
        "r",
        codex_approvals.COMMAND_APPROVAL,
        params,
        subagent=False,
        file_changes=None,
        diff_preview=None,
    )
    _shows_no_key(card.label)
    assert KEY in card.title


def test_threads() -> None:
    _THREAD_REGISTRY.clear()
    title = _across(37)
    _shows_no_key(_format_thread_list([{"id": "T-1", "title": title}]))
    _shows_no_key(_format_thread_detail("T-1", {"title": title}))


def test_agy_background_title(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = agy._runner()
    with apply_run_options(EngineRunOptions(permission_mode="full")):
        state = runner.new_state("p", None)
        agy._feed(runner, state, agy._bg_lines()[:4])
        action = state.pending_actions["step-2"]
        prefix = len("⏳ background: ")
        state.pending_actions["step-2"] = type(action)(
            id=action.id,
            kind=action.kind,
            title=_across(_BACKGROUND_TITLE_CHARS - prefix),
            detail=action.detail,
        )
        state.tasks["cmd:2"].background_from -= 6.0
        (row,) = runner._background_title_updates(state)
    assert isinstance(row, ActionEvent)
    assert row.action.title.startswith("⏳ background: x")
    _shows_no_key(row.action.title)


# --- Claude ---------------------------------------------------------------------


def _task(description: str, **extra: Any) -> dict[str, Any]:
    return {
        "type": "system",
        "subtype": "task_started",
        "task_id": "b1",
        "tool_use_id": "toolu_b1",
        "task_type": "local_bash",
        "description": description,
        "is_backgrounded": True,
        **extra,
    }


def _done(**extra: Any) -> dict[str, Any]:
    return {
        "type": "system",
        "subtype": "task_notification",
        "task_id": "b1",
        "status": "completed",
        **extra,
    }


@pytest.mark.parametrize(
    "description", [f"curl -H 'x-api-key: {KEY}' https://e.example", _across(80)]
)
def test_claude_finished_shell_in_the_turn_header(description: str) -> None:
    state, factory = h._state()
    h._first_turn(state, factory)
    h._feed(state, factory, _task(description))
    _shows_no_key(live_task_descriptions(state))
    events = h._feed(state, factory, _done(), h._init())
    (opened,) = [e for e in events if isinstance(e, TurnEvent)]
    assert opened.reason == "task_finished"
    header = rb._turn_header(opened)
    assert header is not None and "Background task finished — " in header
    _shows_no_key(header)


def test_claude_notification_without_a_known_task() -> None:
    state, factory = h._state()
    h._first_turn(state, factory)
    summary = f'Background command "echo {KEY}" completed'
    events = h._feed(state, factory, _done(summary=summary), h._init())
    (opened,) = [e for e in events if isinstance(e, TurnEvent)]
    assert opened.detail is not None and opened.detail["tasks"]
    _shows_no_key(rb._turn_header(opened))


def test_claude_task_listed_in_a_snapshot() -> None:
    state, factory = h._state()
    h._first_turn(state, factory)
    entry = {"task_id": "b1", "task_type": "local_bash", "description": _across(80)}
    h._feed(
        state,
        factory,
        {"type": "system", "subtype": "background_tasks_changed", "tasks": [entry]},
    )
    (label,) = live_task_descriptions(state)
    assert label.startswith("x")
    _shows_no_key(label)


def test_claude_rows_cut_before_the_card() -> None:
    state, factory = h._state()
    h._feed(state, factory, h._init())
    state.steered_commands["u"] = _across(80)
    rows = [
        *h._feed(
            state,
            factory,
            {
                "type": "system",
                "subtype": "informational",
                "level": "warning",
                "content": _across(200),
            },
            {
                "type": "system",
                "subtype": "status",
                "status": None,
                "compact_result": "failed",
                "compact_error": _across(80),
            },
        ),
        *_absorb_injected(state, factory, "u"),
    ]
    titles = {r.action.title.split(" ")[1] for r in rows if isinstance(r, ActionEvent)}
    assert {"steer", "Compaction"} < titles and len(titles) == 3
    _shows_no_key(rows)
