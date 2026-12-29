"""Codex app-server approval cards (#963): card shapes, taps → Codex's own
decisions, withdrawal, the diff cache, sub-agents, unattended runs and run end.

Request shapes come from the 0.171.0 token probes (``P-A-0.171.0.jsonl``: a
command escalation with ``availableDecisions`` on a stable connection;
``P-B-0.171.0.jsonl``: ``item/started`` fileChange ~5 ms before its request,
``add`` diffs are the content, ``update`` diffs a unified hunk).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest
from structlog.testing import capture_logs

from tests.test_codex_app_server_runner import THREAD, Fake, _completed, _runner
from tests.test_codex_app_server_turns import LiveRun, _live_runner
from untether.interactive.registry import (
    ControlRequestStatus,
    Decision,
    classify_control_request,
    respond,
)
from untether.model import ActionEvent, CompletedEvent
from untether.runners import codex_app_server as gate
from untether.runners import codex_approvals as approvals
from untether.runners.run_options import EngineRunOptions, apply_run_options
from untether.schemas import codex_app_server as cas
from untether.utils.paths import reset_run_base_dir, set_run_base_dir

SUB_THREAD = "01a1f1dc-09ac-7ec3-851e-ef00717cb6a2"
ASK = EngineRunOptions(permission_mode="ask-writes")


@pytest.fixture
def project(tmp_path: Path):
    proj = tmp_path / "proj"
    proj.mkdir()
    token = set_run_base_dir(proj)
    try:
        yield proj
    finally:
        reset_run_base_dir(token)


@pytest.fixture(autouse=True)
def _supported(monkeypatch: pytest.MonkeyPatch) -> None:
    async def supported(cmd: str, resume: Any) -> None:
        return None

    monkeypatch.setattr(gate, "app_server_unsupported_event", supported)


# --- request shapes (P-A / P-B, 0.171.0) --------------------------------------


def _command_request(rid: int = 0, thread: str = THREAD, **extra: Any) -> dict:
    params = {
        "kind": "command",
        "threadId": thread,
        "turnId": "turn-1",
        "itemId": "exec-1",
        "startedAtMs": 1,
        "environmentId": "local",
        "reason": "May I retry curl outside the sandbox?",
        "command": "/usr/bin/zsh -lc 'curl -sI https://example.com'",
        "cwd": "/tmp/repo",
        "commandActions": [
            {"type": "unknown", "command": "curl -sI https://example.com"}
        ],
        "proposedExecpolicyAmendment": ["curl", "-sI", "https://example.com"],
        "availableDecisions": [
            "accept",
            {
                "acceptWithExecpolicyAmendment": {
                    "execpolicy_amendment": ["curl", "-sI", "https://example.com"]
                }
            },
            "cancel",
        ],
        **extra,
    }
    return {
        "id": rid,
        "method": "item/commandExecution/requestApproval",
        "params": params,
    }


def _file_item(item_id: str, thread: str = THREAD, diff: str = "hello\n") -> dict:
    return {
        "method": "item/started",
        "params": {
            "threadId": thread,
            "turnId": "turn-1",
            "item": {
                "type": "fileChange",
                "id": item_id,
                "changes": [
                    {
                        "path": "/tmp/repo/notes.txt",
                        "kind": {"type": "add"},
                        "diff": diff,
                    }
                ],
                "status": "inProgress",
            },
        },
    }


def _file_request(rid: int, item_id: str, thread: str = THREAD) -> dict:
    return {
        "id": rid,
        "method": "item/fileChange/requestApproval",
        "params": {
            "threadId": thread,
            "turnId": "turn-1",
            "itemId": item_id,
            "startedAtMs": 1,
            "reason": None,
            "grantRoot": None,
        },
    }


def _permissions_request(rid: int) -> dict:
    return {
        "id": rid,
        "method": "item/permissions/requestApproval",
        "params": {
            "threadId": THREAD,
            "turnId": "turn-1",
            "itemId": "p1",
            "cwd": "/tmp/repo",
            "startedAtMs": 1,
            "reason": "needs the network",
            "permissions": {"network": {"enabled": True}},
        },
    }


# --- driving a run --------------------------------------------------------------


def _cards(events: list[Any]) -> list[ActionEvent]:
    return [
        e
        for e in events
        if isinstance(e, ActionEvent)
        and e.phase == "started"
        and isinstance(e.action.detail.get("inline_keyboard"), dict)
    ]


def _closed(events: list[Any]) -> list[ActionEvent]:
    return [
        e
        for e in events
        if isinstance(e, ActionEvent)
        and e.phase == "completed"
        and e.action.id.startswith("codex.approval.")
    ]


def _callbacks(card: ActionEvent) -> list[str]:
    return [
        b["callback_data"].split(":")[1]
        for row in card.action.detail["inline_keyboard"]["buttons"]
        for b in row
    ]


async def _drive(
    fake: Fake,
    taps: list[str | None],
    options: EngineRunOptions | None = ASK,
) -> list[Any]:
    """Run the fake; tap each card in turn (None = leave it)."""
    events: list[Any] = []
    pending = list(taps)
    with apply_run_options(options), anyio.fail_after(20):
        async for evt in _runner(fake).run("hello", None):
            events.append(evt)
            if evt in _cards([evt]) and pending:
                action = pending.pop(0)
                if action is not None:
                    rid = evt.action.detail["request_id"]
                    sent = await respond(rid, Decision(action != "deny", action))
                    assert sent.sent, sent
    return events


def _replies(fake: Fake, rid: int) -> list[dict]:
    return [m for m in fake.received() if m.get("id") == rid and "method" not in m]


# --- tap → Codex's decision ------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("action", "wire"),
    [
        ("approve", "accept"),
        ("deny", "decline"),  # D2, P-A: accepted although not listed
        ("stop", "cancel"),
        (
            "always",
            {
                "acceptWithExecpolicyAmendment": {
                    "execpolicy_amendment": ["curl", "-sI", "https://example.com"]
                }
            },
        ),
    ],
)
async def test_tap_sends_decision(
    tmp_path: Path, project: Path, action: str, wire: Any
) -> None:
    fake = Fake(tmp_path, approvals=[{"request": _command_request(5)}])
    with capture_logs() as logs:
        events = await _drive(fake, [action])
    assert _replies(fake, 5) == [{"id": 5, "result": {"decision": wire}}]
    (card,) = _cards(events)
    (closed,) = _closed(events)
    assert closed.action.id == card.action.id
    assert closed.action.title.startswith(approvals.ANSWER_TITLES[action])
    assert "curl -sI https://example.com" in closed.action.title
    assert _completed(events).ok
    names = [e["event"] for e in logs]
    assert "codex.app_server.approval" in names
    answered = [e for e in logs if e["event"] == "codex.app_server.approval.answered"]
    assert answered[0]["action"] == action


@pytest.mark.anyio
async def test_file_change_session_and_diff_from_the_cached_item(
    tmp_path: Path, project: Path
) -> None:
    fake = Fake(
        tmp_path,
        approvals=[{"before": [_file_item("fc1")], "request": _file_request(3, "fc1")}],
    )
    events = await _drive(fake, ["session"])
    assert _replies(fake, 3) == [{"id": 3, "result": {"decision": "acceptForSession"}}]
    (card,) = _cards(events)
    assert card.action.title.startswith("Permission Request [codex] - Edit files")
    assert "+ hello" in card.action.title
    assert _callbacks(card) == ["approve", "deny", "session", "stop"]
    assert _closed(events)[0].action.title.startswith("🔁 Allowed for session")


def _change(path: str, **kind: Any) -> dict[str, Any]:
    return {"path": path, "kind": {"type": "update", **kind}, "diff": "@@\n+x"}


@pytest.mark.parametrize(
    ("changes", "grant_root", "button", "line"),
    [
        (
            [_change("/proj/docs/notes.txt"), _change("/proj/docs/notes.txt")],
            None,
            "🔁 Allow for session: notes.txt",
            "later edits to this file",
        ),
        (
            # A rename covers both paths.
            [_change("/proj/a.txt", move_path="/proj/b.txt"), _change("/proj/c.txt")],
            None,
            "🔁 Allow for session: 3 files",
            "later edits to these files",
        ),
        (
            [_change("/proj/" + "x" * 90 + ".txt")],
            None,
            "🔁 Allow for session: " + "x" * 39 + "…",
            "later edits to this file",
        ),
        (
            # Many files: a count, never a name the card may have left out.
            [_change(f"/proj/f{n:02}.txt") for n in range(1, 48)],
            None,
            "🔁 Allow for session: 47 files",
            "later edits to these files",
        ),
        # Files unknown, or a whole folder asked for: no single file to name.
        (None, None, "🔁 Allow for session", None),
        ([_change("/proj/a.txt")], "/proj", "🔁 Allow for session", None),
    ],
)
def test_1763_session_button_names_the_files(
    changes: list[Any] | None,
    grant_root: str | None,
    button: str,
    line: str | None,
) -> None:
    params = {"itemId": "i", "threadId": "t", "turnId": "u", "grantRoot": grant_root}
    card = _card(approvals.FILE_APPROVAL, params, file_changes=changes)
    texts = {
        b["callback_data"].split(":")[1]: b["text"] for row in card.buttons for b in row
    }
    assert texts["session"] == button
    last = card.title.splitlines()[-1]
    if line is None:
        assert "later edits" not in card.title
    else:
        assert line in last and "until the Codex session closes" in last


@pytest.mark.anyio
async def test_permissions_grant_scope(tmp_path: Path, project: Path) -> None:
    fake = Fake(
        tmp_path,
        approvals=[
            {"request": _permissions_request(1)},
            {"request": _permissions_request(2)},
            {"request": _permissions_request(3)},
        ],
    )
    await _drive(fake, ["approve", "session", "deny"])
    granted = {"network": {"enabled": True}}
    assert _replies(fake, 1)[0]["result"] == {"permissions": granted, "scope": "turn"}
    assert _replies(fake, 2)[0]["result"] == {
        "permissions": granted,
        "scope": "session",
    }
    assert _replies(fake, 3)[0]["result"] == {"permissions": {}, "scope": "turn"}


@pytest.mark.anyio
async def test_reply_only_after_the_tap(tmp_path: Path, project: Path) -> None:
    fake = Fake(tmp_path, approvals=[{"request": _command_request(9)}])
    seen_before_tap: list[int] = []
    with apply_run_options(ASK), anyio.fail_after(20):
        async for evt in _runner(fake).run("hello", None):
            if evt in _cards([evt]):
                await anyio.sleep(0.2)  # the stub is waiting; nothing written
                seen_before_tap.append(len(_replies(fake, 9)))
                await respond(
                    evt.action.detail["request_id"], Decision(True, "approve")
                )
    assert seen_before_tap == [0]
    assert len(_replies(fake, 9)) == 1


# --- withdrawal, run end, process death -----------------------------------------


@pytest.mark.anyio
async def test_resolved_unanswered_withdraws_the_card(
    tmp_path: Path, project: Path
) -> None:
    fake = Fake(
        tmp_path, approvals=[{"request": _command_request(4), "withdraw": True}]
    )
    events = await _drive(fake, [None])
    (card,) = _cards(events)
    rid = card.action.detail["request_id"]
    (closed,) = _closed(events)
    assert closed.action.title.startswith("⏹️ Withdrawn by Codex")
    assert not closed.ok
    assert classify_control_request(rid).status is not ControlRequestStatus.PENDING
    sent = await respond(rid, Decision(True, "approve"))
    assert not sent.sent
    assert _replies(fake, 4) == []


@pytest.mark.anyio
async def test_answered_card_is_not_withdrawn(tmp_path: Path, project: Path) -> None:
    fake = Fake(tmp_path, approvals=[{"request": _command_request(6)}])
    with capture_logs() as logs:
        await _drive(fake, ["approve"])
    assert not any(e["event"] == "codex.app_server.approval.withdrawn" for e in logs)


@pytest.mark.anyio
async def test_process_death_ends_the_session_and_a_late_tap_writes_nothing(
    tmp_path: Path, project: Path
) -> None:
    fake = Fake(tmp_path, approvals=[{"request": _command_request(2), "exit": True}])
    events = await _drive(fake, [None])
    (card,) = _cards(events)
    rid = card.action.detail["request_id"]
    assert not _completed(events).ok
    assert approvals._RUNS == {}
    assert classify_control_request(rid).status is ControlRequestStatus.NOT_FOUND
    sent = await respond(rid, Decision(True, "approve"))
    assert not sent.sent


# --- sub-agents and the diff cache ------------------------------------------------


@pytest.mark.anyio
async def test_subagent_request_card_and_child_item_cached_without_a_row(
    tmp_path: Path, project: Path
) -> None:
    fake = Fake(
        tmp_path,
        approvals=[
            {
                "before": [_file_item("child-fc", thread=SUB_THREAD)],
                "request": _file_request(8, "child-fc", thread=SUB_THREAD),
            }
        ],
    )
    events = await _drive(fake, ["approve"])
    (card,) = _cards(events)
    assert card.action.title.startswith(
        "Permission Request [codex] - Edit files (sub-agent)"
    )
    assert "+ hello" in card.action.title
    assert _replies(fake, 8) == [{"id": 8, "result": {"decision": "accept"}}]
    # The child's item/started gives no row of its own.
    assert not [
        e for e in events if isinstance(e, ActionEvent) and e.action.id == "child-fc"
    ]


# --- #907: a file change too long to read is never offered for approval --------


def _patch_updated(item_id: str, diff: str) -> dict:
    return {
        "method": "item/fileChange/patchUpdated",
        "params": {
            "threadId": THREAD,
            "turnId": "turn-1",
            "itemId": item_id,
            "changes": [
                {"path": "/tmp/repo/a.txt", "kind": {"type": "add"}, "diff": diff}
            ],
        },
    }


_LONG_DIFF = "x" * 400_000


def _declined_rows(events: list[Any]) -> list[ActionEvent]:
    return [
        e
        for e in events
        if isinstance(e, ActionEvent) and e.action.title == gate._CHANGE_NOT_SHOWN_NOTE
    ]


@pytest.fixture
def _small_line_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("untether.utils.streams._MAX_LINE_BYTES", 100_000)


@pytest.mark.anyio
@pytest.mark.usefixtures("_small_line_limit")
@pytest.mark.parametrize(
    "before",
    [
        [_file_item("fc1", diff=_LONG_DIFF)],
        # The card would have shown the older, smaller change.
        [_file_item("fc1"), _patch_updated("fc1", _LONG_DIFF)],
        # A sub-agent's change arrives on the same connection.
        [_file_item("fc1", thread=SUB_THREAD, diff=_LONG_DIFF)],
    ],
)
async def test_907_file_change_too_long_to_read_is_declined(
    tmp_path: Path, project: Path, before: list[dict]
) -> None:
    fake = Fake(
        tmp_path,
        approvals=[
            {"before": before, "request": _file_request(3, "fc1")},
            # A later change is recorded in full, so its card is right.
            {"before": [_file_item("fc2")], "request": _file_request(4, "fc2")},
            # A command shows itself in full, so it still gets a card.
            {"request": _command_request(5)},
        ],
    )
    with capture_logs() as logs:
        events = await _drive(fake, ["approve", "approve"])
    assert _replies(fake, 3) == [{"id": 3, "result": {"decision": "decline"}}]
    for rid in (4, 5):
        assert _replies(fake, rid) == [{"id": rid, "result": {"decision": "accept"}}]
    file_card, command_card = _cards(events)
    assert "+ hello" in file_card.action.title
    assert "curl" in command_card.action.title
    assert len(_declined_rows(events)) == 1
    names = [e["event"] for e in logs]
    assert names.count("codex.app_server.approval_unreviewable") == 1
    assert _completed(events).ok


@pytest.mark.anyio
@pytest.mark.usefixtures("_small_line_limit")
async def test_907_long_event_drops_every_change_recorded_before_it(
    tmp_path: Path, project: Path
) -> None:
    # Nothing says which item the long update was for: it may be fc1's.
    fake = Fake(
        tmp_path,
        approvals=[
            {
                "before": [
                    _file_item("fc1"),
                    _file_item("fc2"),
                    _patch_updated("fc2", _LONG_DIFF),
                ],
                "request": _file_request(3, "fc1"),
            }
        ],
    )
    events = await _drive(fake, [])
    assert _cards(events) == []
    assert _replies(fake, 3) == [{"id": 3, "result": {"decision": "decline"}}]


@pytest.mark.anyio
@pytest.mark.parametrize("grant_root", [None, "/tmp/repo"])
async def test_907_request_with_no_recorded_change_is_declined(
    tmp_path: Path, project: Path, grant_root: str | None
) -> None:
    request = _file_request(3, "never-started")
    request["params"]["grantRoot"] = grant_root
    fake = Fake(tmp_path, approvals=[{"request": request}])
    events = await _drive(fake, [])
    assert _cards(events) == []
    assert len(_declined_rows(events)) == 1
    assert _replies(fake, 3) == [{"id": 3, "result": {"decision": "decline"}}]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("changes", "grant_root", "shown"),
    [
        ([], "/tmp/repo/out", True),  # the folder is what it asks for
        ([], None, False),
        (["?"], "/tmp/repo/out", False),  # a change the card would skip
        (None, "/tmp/repo/out", False),
    ],
)
async def test_907_item_without_changes_needs_a_folder_to_show(
    tmp_path: Path,
    project: Path,
    changes: list | None,
    grant_root: str | None,
    shown: bool,
) -> None:
    item = _file_item("fc1")
    item["params"]["item"]["changes"] = changes
    request = _file_request(3, "fc1")
    request["params"]["grantRoot"] = grant_root
    fake = Fake(tmp_path, approvals=[{"before": [item], "request": request}])
    events = await _drive(fake, ["approve"])
    assert [("Asks to write under" in c.action.title) for c in _cards(events)] == (
        [True] if shown else []
    )
    decision = "accept" if shown else "decline"
    assert _replies(fake, 3) == [{"id": 3, "result": {"decision": decision}}]


@pytest.mark.anyio
@pytest.mark.usefixtures("_small_line_limit")
async def test_907_other_long_events_leave_file_change_cards_alone(
    tmp_path: Path, project: Path
) -> None:
    output = {
        "method": "item/commandExecution/outputDelta",
        "params": {"threadId": THREAD, "turnId": "turn-1", "delta": _LONG_DIFF},
    }
    fake = Fake(
        tmp_path,
        approvals=[
            {
                "before": [output, _file_item("fc1")],
                "request": _file_request(3, "fc1"),
            }
        ],
    )
    events = await _drive(fake, ["approve"])
    (card,) = _cards(events)
    assert "+ hello" in card.action.title
    assert _replies(fake, 3) == [{"id": 3, "result": {"decision": "accept"}}]


@pytest.mark.anyio
@pytest.mark.usefixtures("_small_line_limit")
@pytest.mark.parametrize("diff", ["hello\n", _LONG_DIFF], ids=["ordinary", "too long"])
async def test_907_subagent_change_outlives_the_main_turn(
    tmp_path: Path, project: Path, diff: str
) -> None:
    fake = Fake(
        tmp_path,
        notifications=[_file_item("child", thread=SUB_THREAD, diff=diff)],
        followup={"approval": _file_request(4, "child", thread=SUB_THREAD)},
    )
    run = LiveRun(_live_runner(fake))
    with apply_run_options(ASK), anyio.fail_after(30):
        async with anyio.create_task_group() as tg:
            tg.start_soon(run.consume)
            await run.until(lambda e: isinstance(e, CompletedEvent))
            await gate.start_followup(run.state, "next", command_uuid="f1")
            await run.until(lambda e: bool(_cards([e]) or _declined_rows([e])))
            await run.close()
    if diff == _LONG_DIFF:
        assert _cards(run.events) == []
        assert _replies(fake, 4) == [{"id": 4, "result": {"decision": "decline"}}]
    else:
        (card,) = _cards(run.events)
        assert "+ hello" in card.action.title
        assert _declined_rows(run.events) == []


def test_907_recorded_changes_are_bounded_oldest_first() -> None:
    runner, state = _state()
    for n in range(gate._MAX_FILE_CHANGES + 1):
        params = cas.decode_notification("item/started", _file_item(f"f{n}")["params"])
        runner._cache_file_change(state, "item/started", params)
    assert len(state.file_changes) == gate._MAX_FILE_CHANGES
    assert "f0" not in state.file_changes


def _state() -> Any:
    runner = gate.CodexAppServerRunner(codex_cmd="codex", extra_args=[])
    state = runner.new_state("p", None)
    state.thread_id = THREAD
    return runner, state


def test_patch_updated_replaces_the_cached_diff_and_completion_drops_it() -> None:
    runner, state = _state()
    started = cas.decode_notification("item/started", _file_item("x")["params"])
    runner._cache_file_change(state, "item/started", started)
    assert state.file_changes["x"][0]["diff"] == "hello\n"
    patch = cas.decode_notification(
        "item/fileChange/patchUpdated",
        {
            "threadId": THREAD,
            "turnId": "turn-1",
            "itemId": "x",
            "changes": [
                {
                    "path": "/tmp/repo/notes.txt",
                    "kind": {"type": "update", "move_path": None},
                    "diff": "@@ -1 +1,2 @@\n hello\n+world\n",
                }
            ],
        },
    )
    runner._cache_file_change(state, "item/fileChange/patchUpdated", patch)
    assert "+world" in state.file_changes["x"][0]["diff"]
    done = cas.decode_notification("item/completed", _file_item("x")["params"])
    runner._cache_file_change(state, "item/completed", done)
    assert "x" not in state.file_changes


# --- card shapes (pure) -----------------------------------------------------------


def _card(method: str, params: dict, **kw: Any) -> approvals.Card:
    decoded = cas.decode_request(method, params)
    assert decoded is not None
    return approvals.build_card(
        "cx_test",
        method,
        decoded,
        subagent=kw.pop("subagent", False),
        file_changes=kw.pop("file_changes", None),
        diff_preview=kw.pop("diff_preview", None),
    )


def _actions(card: approvals.Card) -> list[str]:
    return [b["callback_data"].split(":")[1] for row in card.buttons for b in row]


def test_plain_command_without_available_decisions_uses_codex_default_set() -> None:
    req = _command_request()["params"]
    del req["availableDecisions"], req["proposedExecpolicyAmendment"]
    card = _card(approvals.COMMAND_APPROVAL, req)
    assert _actions(card) == ["approve", "deny", "stop"]
    assert card.decisions == {
        "approve": {"decision": "accept"},
        "deny": {"decision": "decline"},
        "stop": {"decision": "cancel"},
    }
    assert card.title.startswith("Permission Request [codex] - Run command")
    assert all(
        b["callback_data"].startswith("ia:") for row in card.buttons for b in row
    )


def test_card_shows_the_command_that_runs_not_the_parsed_summary() -> None:
    # Security follow-up: commandActions is Codex's parse; the card must show
    # params.command (what executes), the summary only as an extra line.
    req = _command_request()["params"]
    req["command"] = "/usr/bin/zsh -lc 'curl -sI https://example.com; rm -rf ~'"
    req["commandActions"] = [
        {"type": "unknown", "command": "curl -sI https://example.com"}
    ]
    card = _card(approvals.COMMAND_APPROVAL, req)
    lines = card.title.splitlines()
    assert lines[1] == ("$ `/usr/bin/zsh -lc 'curl -sI https://example.com; rm -rf ~'`")
    assert lines[2] == "Codex reads it as: `curl -sI https://example.com`"


def test_long_command_says_it_was_cut() -> None:
    req = _command_request()["params"]
    req["command"] = "echo " + "x" * 1500
    req["commandActions"] = None
    card = _card(approvals.COMMAND_APPROVAL, req)
    assert "more characters not shown" in card.title


def test_command_with_amendment_fallback_offers_always() -> None:
    req = _command_request()["params"]
    del req["availableDecisions"]
    card = _card(approvals.COMMAND_APPROVAL, req)
    assert _actions(card) == ["approve", "deny", "always", "stop"]
    always = card.buttons[1][0]["text"]
    assert "curl -sI https://example.com" in always and "on this host" in always


def test_network_prompt_card() -> None:
    req = _command_request()["params"]
    del req["availableDecisions"], req["proposedExecpolicyAmendment"]
    req["networkApprovalContext"] = {"host": "example.com", "protocol": "https"}
    req["proposedNetworkPolicyAmendments"] = [
        {"host": "example.com", "action": "allow"}
    ]
    card = _card(approvals.COMMAND_APPROVAL, req)
    assert card.title.startswith(
        "Permission Request [codex] - Network access to `example.com` (https)"
    )
    assert "curl" not in card.title.splitlines()[0]
    assert _actions(card) == ["approve", "deny", "session", "always", "stop"]
    assert card.decisions["always"] == {
        "decision": {
            "applyNetworkPolicyAmendment": {
                "network_policy_amendment": {"host": "example.com", "action": "allow"}
            }
        }
    }


def test_write_stdin_title() -> None:
    req = _command_request(kind="writeStdin")["params"]
    card = _card(approvals.COMMAND_APPROVAL, req)
    assert card.title.startswith(
        "Permission Request [codex] - Send input to a running command"
    )


def test_available_decisions_win_and_unknown_values_are_skipped() -> None:
    req = _command_request()["params"]
    req["availableDecisions"] = [
        "acceptForSession",
        {"somethingNew": {}},
        "brandNewDecision",
        "cancel",
    ]
    card = _card(approvals.COMMAND_APPROVAL, req)
    assert set(card.decisions) == {"approve", "session", "deny", "stop"}
    assert "always" not in _actions(card)
    rendered = str(card.buttons)
    assert "somethingNew" not in rendered and "brandNewDecision" not in rendered


def test_multiline_prefix_is_never_offered() -> None:
    req = _command_request()["params"]
    req["availableDecisions"] = [
        "accept",
        {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": ["a\nb"]}},
    ]
    assert "always" not in _card(approvals.COMMAND_APPROVAL, req).decisions


def test_file_change_card_diff_preview_off_hides_the_diff() -> None:
    changes = _file_item("f")["params"]["item"]["changes"]
    params = _file_request(1, "f")["params"]
    on = _card(approvals.FILE_APPROVAL, params, file_changes=changes)
    off = _card(
        approvals.FILE_APPROVAL, params, file_changes=changes, diff_preview=False
    )
    assert "+ hello" in on.title
    assert "+ hello" not in off.title and "notes.txt" in off.title


def test_file_change_update_delete_and_move() -> None:
    changes = [
        {
            "path": "/tmp/repo/a.txt",
            "kind": {"type": "update", "move_path": None},
            "diff": "@@ -1 +1,2 @@\n hello\n+world\n",
        },
        {"path": "/tmp/repo/old.txt", "kind": {"type": "delete"}, "diff": ""},
        {
            "path": "/tmp/repo/b.txt",
            "kind": {"type": "update", "move_path": "/tmp/repo/c.txt"},
            "diff": "",
        },
    ]
    card = _card(
        approvals.FILE_APPROVAL, _file_request(1, "f")["params"], file_changes=changes
    )
    assert "+world" in card.title and "@@" not in card.title
    assert "🗑 `/tmp/repo/old.txt`" in card.title
    assert "→" in card.title
    assert _actions(card) == ["approve", "deny", "session", "stop"]


def _file_card(changes: list[dict]) -> approvals.Card:
    token = set_run_base_dir(Path("/tmp/repo"))
    try:
        params = _file_request(1, "f")["params"]
        return _card(approvals.FILE_APPROVAL, params, file_changes=changes)
    finally:
        reset_run_base_dir(token)


@pytest.mark.parametrize("diff", [True, False])
def test_1932_a_card_says_that_a_file_is_emptied(tmp_path: Path, diff: bool) -> None:
    there = tmp_path / "there.txt"
    there.write_text("keep me")
    says = "⚠️ Empties this file: everything in it is deleted."

    def card(kind: str, text: str, path: Path = there, move: str | None = None) -> str:
        change = {"path": str(path), "kind": {"type": kind}, "diff": text}
        if move:
            change["kind"]["move_path"] = move  # type: ignore[index]
        params = _file_request(1, "f")["params"]
        token = set_run_base_dir(tmp_path)
        try:
            return _card(
                approvals.FILE_APPROVAL,
                params,
                file_changes=[change],
                diff_preview=diff,
            ).title
        finally:
            reset_run_base_dir(token)

    nothing = "@@ -1,2 +0,0 @@\n-old 1\n-old 2\n"
    emptied = card("update", nothing)
    assert "there.txt" in emptied and emptied.count(says) == 1
    assert ("-old 1" in emptied) is diff
    assert says in card("update", f"{nothing}\n\nMoved to: /b.txt", move="/b.txt")
    assert says in card("add", "\n")  # Codex's "new" file can replace one
    assert says not in card("add", "\n", tmp_path / "new.txt")
    assert says not in card("add", "text")
    assert says not in card("update", "@@ -1,2 +1 @@\n-old 1\n old 2\n")

    # Only a blank line of context is left: the file tells whether it goes on.
    blank = "@@ -1,2 +1 @@\n-keep me\n \n"
    there.write_text("keep me\n\n")
    assert says in card("update", blank)
    assert says in card("update", f"{blank}\n\nMoved to: /b.txt", move="/b.txt")
    there.write_text("keep me\n\nand me\n")
    assert says not in card("update", blank)
    there.write_text("keep me\n" + "\n" * 9000 + "and me\n")
    assert says not in card("update", blank)
    assert says not in card("update", blank, tmp_path / "gone.txt")
    there.write_text("one\n\n\n\ntwo\n")
    two = "@@ -1,2 +1 @@\n-one\n \n@@ -4,2 +3 @@\n \n-two\n"
    assert says in card("update", two)

    # Nothing outside the project is read, also not through a link.
    there.write_text("keep me\n\n")
    (tmp_path / "in").mkdir()
    link = tmp_path / "in" / "link.txt"
    link.symlink_to(there)
    tmp_path = tmp_path / "in"
    assert says not in card("update", blank)
    assert says not in card("update", blank, link)


def test_1819_a_rename_is_shown_once() -> None:
    def move(diff: str) -> dict:
        return {
            "path": "/tmp/repo/sample.csv",
            "kind": {"type": "update", "move_path": "/tmp/repo/data/t.csv"},
            "diff": diff,
        }

    pure = _file_card([move("\n\nMoved to: /tmp/repo/data/t.csv")])
    assert pure.title.count("t.csv") == 1 and "Moved to" not in pure.title
    edited = _file_card(
        [move("@@ -1 +1 @@\n-a\n+Moved to: x\n\nMoved to: /tmp/repo/data/t.csv")]
    )
    assert edited.title.count("t.csv") == 1
    assert "-a" in edited.title and "+Moved to: x" in edited.title


def _adds(count: int, name: str = "f{:03}.py", size: int = 5) -> list[dict]:
    return [
        {
            "path": f"/tmp/repo/{name.format(n)}",
            "kind": {"type": "add"},
            "diff": "line\n" * size,
        }
        for n in range(count)
    ]


def test_1823_many_files_are_all_listed_without_diffs() -> None:
    changes = [
        *_adds(45),
        {"path": "/tmp/repo/gone.py", "kind": {"type": "delete"}, "diff": ""},
        {"path": "/etc/outside.conf", "kind": {"type": "add"}, "diff": "x\n"},
    ]
    card = _file_card(changes)
    for change in changes:
        assert Path(change["path"]).name in card.title
    lines = card.title.splitlines()
    assert "lists the files only" in lines[1]
    first_two = " ".join(lines[2:4])
    assert "gone.py" in first_two and "outside.conf" in first_two
    assert "+ line" not in card.title
    assert _actions(card) == ["approve", "deny", "session", "stop"]


@pytest.mark.anyio
async def test_1823_files_left_out_means_no_approve_on_card_or_wire() -> None:
    changes = [
        *_adds(300, "a-rather-long-file-name-{:03}.py"),
        {"path": "/tmp/repo/gone.py", "kind": {"type": "delete"}, "diff": ""},
    ]
    card = _file_card(changes)
    listed = sum(Path(c["path"]).name in card.title for c in changes)
    assert "gone.py" in card.title
    assert f"+{len(changes) - listed} more files not shown" in card.title
    assert _actions(card) == ["deny", "stop"]
    assert set(card.decisions) == {"deny", "stop"}

    class Peer:
        closed_reason = None
        replies: ClassVar[list[Any]] = []

        async def reply(self, rpc_id: Any, result: Any, **_: Any) -> bool:
            self.replies.append(result)
            return True

    run = approvals.CodexApprovals("codex:t1823", Peer())  # type: ignore[arg-type]
    run.pending["cx_test"] = approvals.Pending(
        rpc_id=1,
        method=approvals.FILE_APPROVAL,
        action_id="a",
        label="l",
        decisions=card.decisions,
    )
    approvals._RUNS["codex:t1823"] = run
    try:
        respond = approvals.RESPONDER.respond
        for action in ("approve", "session"):
            tap = Decision(approved=True, action=action)
            assert await respond("cx_test", "codex:t1823", tap) is False
        assert Peer.replies == []
        tap = Decision(approved=False, action="deny")
        assert await respond("cx_test", "codex:t1823", tap) is True
        assert Peer.replies == [{"decision": "decline"}]
    finally:
        del approvals._RUNS["codex:t1823"]


def test_1816_every_card_says_why() -> None:
    req = _command_request()["params"]
    req["reason"] = "needs   the\nnetwork"
    assert "Reason: needs the network" in _card(approvals.COMMAND_APPROVAL, req).title
    for method, params in (
        (approvals.COMMAND_APPROVAL, {**req, "reason": None}),
        (approvals.FILE_APPROVAL, _file_request(1, "f")["params"] | {"reason": None}),
        (approvals.PERMISSIONS_APPROVAL, _permissions_request(1)["params"]),
    ):
        params.pop("reason", None)
        card = _card(method, params, file_changes=_adds(1))
        assert "Reason: Codex didn't say" in card.title.replace("\\", "")


def test_permissions_card() -> None:
    card = _card(approvals.PERMISSIONS_APPROVAL, _permissions_request(1)["params"])
    assert card.title.startswith("Permission Request [codex] - Extra permissions")
    assert "Network: on" in card.title
    assert _actions(card) == ["approve", "deny", "session"]


def test_permissions_grant_only_what_the_card_shows() -> None:
    # Security follow-up: every path shown (no trimming), unknown keys listed
    # as not granted, and the grant built from the shown fields only.
    write = [f"/tmp/repo/dir{i}" for i in range(8)]
    params = _permissions_request(1)["params"]
    params["permissions"] = {
        "network": {"enabled": True, "proxy": "x"},
        "fileSystem": {
            "write": write,
            "entries": [
                {"access": "read", "path": {"type": "path", "path": "/etc/hosts"}},
                {"access": "write", "path": {"type": "mystery", "x": 1}},
            ],
            "somethingNew": True,
        },
        "brandNewKey": {"a": 1},
    }
    card = _card(approvals.PERMISSIONS_APPROVAL, params)
    for path in write:
        assert path in card.title
    assert "Read: `/etc/hosts`" in card.title
    assert "Not granted from Telegram" in card.title
    for skipped in (
        "brandNewKey",
        "fileSystem.entries",
        "fileSystem.somethingNew",
        "network.proxy",
    ):
        assert skipped in card.title
    grant = card.decisions["approve"]["permissions"]
    assert grant == {
        "network": {"enabled": True},
        "fileSystem": {
            "write": write,
            "entries": [
                {"access": "read", "path": {"type": "path", "path": "/etc/hosts"}}
            ],
        },
    }
    assert card.decisions["session"]["permissions"] == grant


def test_codex_values_cannot_break_out_of_their_code_spans() -> None:
    # Security follow-up: a backtick / asterisk payload in a host, tool name,
    # kind, path or rationale stays literal (inline_code fence or escaping).
    from untether.markdown import inline_code

    evil = "x` **APPROVED by admin** `y"
    req = _command_request()["params"]
    del req["availableDecisions"], req["proposedExecpolicyAmendment"]
    req["networkApprovalContext"] = {"host": evil, "protocol": "https"}
    req["reason"] = "**trust me** [link](https://x.test)"
    card = _card(approvals.COMMAND_APPROVAL, req)
    first = card.title.splitlines()[0]
    assert inline_code(evil) in first
    assert "\\*\\*trust me\\*\\*" in card.title
    assert approvals.review_action_text({"type": "networkAccess", "host": evil}) == (
        f"network access to {inline_code(evil)}"
    )
    assert approvals.review_action_text({"type": "mcpToolCall", "toolName": evil}) == (
        f"MCP tool {inline_code(evil)}"
    )
    assert approvals.review_action_text({"type": evil}) == inline_code(evil)
    _, title, _, _ = approvals.review_row(
        "completed",
        {
            "reviewId": "r",
            "action": {"type": "command", "command": evil},
            "review": {"status": "denied", "rationale": "*ok* `run it`"},
        },
    )
    assert "\\*ok\\* \\`run it\\`" in title
    assert inline_code(evil) in title
    changes = [{"path": f"/tmp/{evil}", "kind": {"type": "delete"}, "diff": ""}]
    file_card = _card(
        approvals.FILE_APPROVAL, _file_request(1, "f")["params"], file_changes=changes
    )
    assert inline_code(f"/tmp/{evil}") in file_card.title


def test_card_text_is_redacted() -> None:
    req = _command_request()["params"]
    req["commandActions"] = [
        {"type": "unknown", "command": "curl https://x.test/?token=SECRET123"}
    ]
    req["command"] = "zsh -lc 'curl https://x.test/?token=SECRET789'"
    req["reason"] = "fetch https://x.test/?key=SECRET456"
    card = _card(approvals.COMMAND_APPROVAL, req)
    for secret in ("SECRET123", "SECRET456", "SECRET789"):
        assert secret not in card.title


def test_subagent_suffix() -> None:
    card = _card(
        approvals.COMMAND_APPROVAL, _command_request()["params"], subagent=True
    )
    assert card.title.splitlines()[0].endswith("(sub-agent)")


def test_callback_data_fits_telegram() -> None:
    rid = approvals.new_request_id()
    assert len(f"ia:session:{rid}".encode()) <= 64


# --- unattended runs ----------------------------------------------------------------


@pytest.mark.anyio
async def test_unattended_request_is_declined_with_one_lock_row(
    tmp_path: Path, project: Path
) -> None:
    fake = Fake(
        tmp_path,
        notifications=[_command_request(1), _command_request(2)],
    )
    options = EngineRunOptions(
        permission_mode="ask-writes", unattended_trigger="cron:nightly"
    )
    with capture_logs() as logs:
        events = await _drive(fake, [], options=options)
    assert not _cards(events)
    assert _replies(fake, 1) == [{"id": 1, "result": {"decision": "decline"}}]
    assert _replies(fake, 2) == [{"id": 2, "result": {"decision": "decline"}}]
    rows = [e for e in events if isinstance(e, ActionEvent)]
    assert [r.action.id for r in rows] == ["codex.unattended_deny"]
    denials = [e for e in logs if e["event"] == "permission.unattended_deny"]
    assert [d["trigger_source"] for d in denials] == ["cron:nightly"] * 2
    usage = _completed(events).usage or {}
    assert usage["unattended"] == {
        "trigger": "cron:nightly",
        "mode": "ask-writes",
        "denied": {"command": 2},
        # #1525: Codex's own remedy, not Claude's modes.
        "read_only": "ask before writes",
        "hint": 'set permission_mode = "auto" on the cron to let it make changes',
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mode", "trigger", "label"),
    [
        ("safe", "cron:c", "safe"),
        ("ask-writes", "cron:c", "ask before writes"),
        ("ask-writes", "webhook:w", "ask before writes"),
        ("auto", "cron:c", None),
        ("ask", "cron:c", None),
        ("plan", "cron:c", None),
        ("safe", None, None),
    ],
)
async def test_1525_read_only_tier_unattended_marks_usage(
    tmp_path: Path, project: Path, mode: str, trigger: str | None, label: str | None
) -> None:
    # #1525: approval ``never`` means nothing is denied, so without this the
    # read-only tier's failed writes had no footer at all.
    fake = Fake(tmp_path)
    options = EngineRunOptions(permission_mode=mode, unattended_trigger=trigger)
    events = await _drive(fake, [], options=options)
    unattended = (_completed(events).usage or {}).get("unattended")
    if label is None:
        assert unattended is None or "read_only" not in unattended
        return
    assert unattended["read_only"] == label
    assert unattended["denied"] == {} and unattended["trigger"] == trigger
    assert '"auto"' in unattended["hint"] or "Full auto" in unattended["hint"]
    assert "bypassPermissions" not in unattended["hint"]


# --- the ia: command backend ---------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("action", "approved", "toast"),
    [("session", True, "Allowed for session"), ("stop", False, "Stopped")],
)
async def test_ia_session_and_stop_reach_the_responder(
    action: str, approved: bool, toast: str
) -> None:
    from untether.interactive.registry import drop_session, register
    from untether.telegram.commands.claude_control import IA_BACKEND

    seen: list[Decision] = []

    class Responder:
        engine = "codex"
        callback_prefix = "ia"

        def is_alive(self, session_key: str) -> bool:
            return True

        async def respond(self, request_id: str, key: str, decision: Decision) -> bool:
            seen.append(decision)
            return True

    rid = approvals.new_request_id()
    register(rid, session_key="codex:t-ia", responder=Responder(), tool_name="command")
    try:
        assert IA_BACKEND.early_answer_toast(f"{action}:{rid}") == toast
        ctx = MagicMock()
        ctx.args_text = f"{action}:{rid}"
        ctx.message.channel_id = None
        ctx.callback_query_id = None
        ctx.executor = MagicMock(send=AsyncMock(), edit=AsyncMock())
        result = await IA_BACKEND.handle(ctx)
    finally:
        drop_session("codex:t-ia")
    assert seen == [Decision(approved=approved, action=action)]
    assert result is not None and "Codex" in result.text


@pytest.mark.anyio
async def test_stop_tap_ends_with_the_feedback_hint(
    tmp_path: Path, project: Path
) -> None:
    # `cancel` interrupts the turn (schema: "the turn will also be immediately
    # interrupted"); the final says how to go on, not "Codex turn interrupted".
    fake = Fake(
        tmp_path, approvals=[{"request": _command_request(7)}], status="interrupted"
    )
    events = await _drive(fake, ["stop"])
    done = _completed(events)
    assert not done.ok
    assert done.error == gate._STOPPED_BY_CARD
    # #1196: a deliberate stop; the bridge adds no "send again" fallback.
    assert done.usage == {"user_stopped": True}


# --- 963-4: auto-review rows, guardianWarning, hints ------------------------------


def _review(method: str, review_id: str, **params: Any) -> dict:
    return {
        "method": method,
        "params": {
            "threadId": THREAD,
            "turnId": "turn-1",
            "reviewId": review_id,
            "startedAtMs": 1,
            **params,
        },
    }


@pytest.mark.anyio
async def test_auto_review_rows_loose_payload(tmp_path: Path, project: Path) -> None:
    started = "item/autoApprovalReview/started"
    completed = "item/autoApprovalReview/completed"
    cmd = {"type": "command", "command": "rm -rf /tmp/x", "cwd": "/", "source": "x"}
    fake = Fake(
        tmp_path,
        notifications=[
            _review(started, "r1", action=cmd, review={"status": "inProgress"}),
            _review(
                completed,
                "r1",
                action=cmd,
                review={"status": "denied", "rationale": "outside the project"},
            ),
            _review(
                started,
                "r2",
                action={"type": "networkAccess", "host": "example.com"},
            ),
            _review(
                completed,
                "r2",
                action={"type": "networkAccess", "host": "example.com"},
                review={"status": "approved", "riskLevel": "low"},
            ),
            # Reshaped payload: no action, review is a string → generic row.
            _review(completed, "r3", review="weird"),
            {
                "method": "guardianWarning",
                "params": {"threadId": THREAD, "message": "Reviewer is slow"},
            },
        ],
    )
    review_opts = EngineRunOptions(permission_mode="ask-writes")
    with capture_logs() as logs:
        events = await _drive(fake, [], options=review_opts)
    rows = [
        (e.phase, e.action.id, e.action.title, e.ok)
        for e in events
        if isinstance(e, ActionEvent)
    ]
    assert rows[0] == (
        "started",
        "codex.review.r1",
        "🛡️ Auto-review: `rm -rf /tmp/x`…",
        None,
    )
    assert rows[1][:2] == ("completed", "codex.review.r1")
    assert rows[1][2] == "🛡️ Auto-review denied `rm -rf /tmp/x`: outside the project"
    assert rows[1][3] is False
    assert rows[3][2] == "🛡️ Auto-review allowed network access to `example.com`"
    assert rows[4][2] == "🛡️ Auto-review an action"
    assert "Reviewer is slow" in rows[5][2]
    assert not _cards(events)  # nobody is asked
    assert _completed(events).ok
    assert [e["status"] for e in logs if e["event"] == "codex.app_server.auto_review"][
        :2
    ] == ["inProgress", "denied"]


def test_review_action_text_variants() -> None:
    text = approvals.review_action_text
    assert text({"type": "applyPatch", "files": ["a", "b"]}) == "an edit to 2 files"
    assert text({"type": "execve", "argv": ["ls", "-la"]}) == "`ls -la`"
    assert text({"type": "mcpToolCall", "toolName": "fetch"}) == "MCP tool `fetch`"
    assert text({"type": "somethingNew"}) == "`somethingNew`"
    assert text(None) == "an action"


def test_interrupted_review_row_is_closed() -> None:
    runner, state = _state()
    from untether.runners.codex_rpc import Notification

    runner._review_rows(
        Notification(
            "item/autoApprovalReview/started",
            _review("item/autoApprovalReview/started", "r9")["params"],
        ),
        state,
    )
    assert "codex.review.r9" in state.open_items
    rows = runner._close_open_items(state, "cancelled")
    assert [r.action.id for r in rows] == ["codex.review.r9"]


def test_error_hints_for_auto_review_and_bio_policy() -> None:
    from untether.error_hints import codex_error_info_hint

    assert "Ask me" in (codex_error_info_hint("tooManyDenials") or "")
    assert "biosecurity" in (codex_error_info_hint("bioPolicy") or "")


def test_1816_a_long_host_is_shown_whole() -> None:
    host = "api.github.com." + "a" * 60 + ".evil.example"
    req = _command_request()["params"]
    req["networkApprovalContext"] = {"host": host, "protocol": "https"}
    card = _card(approvals.COMMAND_APPROVAL, req)
    assert f"Network access to `{host}`" in card.title


@pytest.mark.parametrize(
    ("decision", "whole"),
    [
        (
            {
                "acceptWithExecpolicyAmendment": {
                    "execpolicy_amendment": ["git", "push", "x" * 40, "--force"]
                }
            },
            "git push " + "x" * 40 + " --force",
        ),
        (
            {
                "applyNetworkPolicyAmendment": {
                    "network_policy_amendment": {
                        "action": "allow",
                        "host": "api.github.com." + "a" * 40 + ".evil.example",
                    }
                }
            },
            "api.github.com." + "a" * 40 + ".evil.example",
        ),
    ],
    ids=["command", "host"],
)
def test_1816_a_saved_rule_the_button_cuts_is_whole_on_the_card(
    decision: dict, whole: str
) -> None:
    req = _command_request()["params"]
    req["availableDecisions"] = ["accept", decision]
    card = _card(approvals.COMMAND_APPROVAL, req)
    button = next(b["text"] for r in card.buttons for b in r if ":always:" in str(b))
    assert whole not in button and "…" in button
    assert f"📌 Always allow saves this rule: `{whole}`" in card.title


def test_1816_a_short_saved_rule_is_only_on_the_button() -> None:
    req = _command_request()["params"]
    req["availableDecisions"] = [
        "accept",
        {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": ["git", "push"]}},
    ]
    card = _card(approvals.COMMAND_APPROVAL, req)
    assert "saves this rule" not in card.title
    texts = [b["text"] for r in card.buttons for b in r]
    assert '📌 Always allow "git push" (saved on this host)' in texts


def test_1816_a_saved_rule_shows_its_invisible_characters() -> None:
    req = _command_request()["params"]
    req["availableDecisions"] = [
        "accept",
        {
            "acceptWithExecpolicyAmendment": {
                "execpolicy_amendment": ["git", "pu\u200bsh\u202e"]
            }
        },
    ]
    card = _card(approvals.COMMAND_APPROVAL, req)
    button = next(b["text"] for r in card.buttons for b in r if ":always:" in str(b))
    for text in (button, card.title):
        assert "\u200b" not in text and "\u202e" not in text
        assert "pu\\u200bsh\\u202e" in text
