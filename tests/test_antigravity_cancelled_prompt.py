# ruff: noqa: F811  (the ``chat`` fixture comes from test_held_queue)
"""#1841: a prompt cancelled before agy answered it isn't carried out later.

agy saves a prompt before the model sees it, and the next turn's model takes
an unanswered one as still to do (agy 1.6.4, one-shot and warm). The next
prompt therefore starts with Untether's note. Mostly through the real main
loop and runner with the fake ``agy``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import anyio
import pytest
import structlog

from tests.test_antigravity_live import CID, FAKE_AGY, FIXTURES
from tests.test_antigravity_subprocess import _real_version_probe  # noqa: F401
from tests.test_held_queue import _clean, chat  # noqa: F401
from untether.model import CompletedEvent, ResumeToken
from untether.runners.antigravity import CANCELLED_PROMPT_NOTE, AntigravityRunner
from untether.utils.antigravity_state import CANCELLED_FILENAME, CancelledStore

pytestmark = pytest.mark.anyio


def _script(chat: Any, *, stop_before: str, turn: int = 0) -> None:
    """agy stops until ``go`` just before the first *stop_before* line of its
    turn number *turn*."""
    turns = (FIXTURES / "warm_two_turns.script").read_text().split("turn:\n")
    lines = turns[turn].splitlines()
    at = next(i for i, line in enumerate(lines) if stop_before in line)
    turns[turn] = "\n".join([*lines[:at], "wait_go:", *lines[at:]]) + "\n"
    text = "turn:\n".join(turns) if chat.warm else turns[0]
    (chat.tmp_path / "agy.script").write_text(text)


def _prompts(chat: Any) -> list[str]:
    """What the latest agy process got on stdin, one entry per message."""
    try:
        record = json.loads(chat.record.read_text())
    except (OSError, ValueError):  # not written yet, or half written
        return []
    lines = record["stdin"].splitlines()
    return [json.loads(line)["message"]["content"] for line in lines]


def _last_is(chat: Any, text: str) -> bool:
    prompts = _prompts(chat)
    return bool(prompts) and prompts[-1].endswith(text)


def _noted(prompt: str) -> bool:
    return prompt.startswith(CANCELLED_PROMPT_NOTE + "\n\n")


def _marked(chat: Any) -> bool:
    return CID in CancelledStore(chat.tmp_path / CANCELLED_FILENAME)


def _cancelled(chat: Any) -> bool:
    return any("cancelled" in c["message"].text for c in chat.transport.edit_calls)


def _answered(chat: Any, count: int) -> bool:
    return (
        sum(
            "done" in c["message"].text and "ONE" in c["message"].text
            for c in (*chat.transport.send_calls, *chat.transport.edit_calls)
        )
        >= count
    )


@pytest.mark.parametrize("how", ["command", "button"])
async def test_next_prompt_says_the_unanswered_one_was_cancelled(
    chat: Any,
    how: str,
) -> None:
    _script(chat, stop_before='"step_type":"agent_response"')

    async def script():
        if how == "command":
            yield chat.msg("/cancel", 12)
        else:
            card = chat.transport.send_calls[0]
            yield chat.tap(card["ref"], "untether:cancel")
        await chat.until(lambda: _cancelled(chat) and _marked(chat))
        chat.go()
        yield chat.msg("TWO", 13)
        await chat.until(lambda: _last_is(chat, "TWO") and not _marked(chat))
        assert _noted(_prompts(chat)[-1])
        await chat.until(lambda: _answered(chat, 1))
        yield chat.msg("THREE", 14)  # told once is enough
        await chat.until(lambda: _last_is(chat, "THREE"))
        assert not _noted(_prompts(chat)[-1])

    await chat.drive(script, mode="full", warm=chat.warm, queue_two=False)


async def test_a_prompt_the_model_had_started_on_is_left_alone(
    chat: Any,
) -> None:
    """agy doesn't repeat those (probed: in a command, between two, mid-text)."""
    _script(chat, stop_before='"event":"result"')

    async def script():
        yield chat.msg("/cancel", 12)
        await chat.until(lambda: _cancelled(chat))
        chat.go()
        yield chat.msg("TWO", 13)
        await chat.until(lambda: _last_is(chat, "TWO"))
        assert not _noted(_prompts(chat)[-1])

    await chat.drive(script, mode="full", warm=chat.warm, queue_two=False)
    assert not _marked(chat)


@pytest.mark.parametrize("ended", [False, True], ids=["running", "ended"])
async def test_cancel_during_background_work_is_noted(chat: Any, ended: bool) -> None:
    """#1926: agy ends the task and tells the model so at the next start; "when
    it stops, write x.txt" was carried out then (4 of 4 without the note, 0 of 3
    with it, agy 1.6.4). Not when the work had ended by itself."""
    _script(chat, stop_before='"event":"result"')

    def step(state: str) -> str:
        update = {
            "conversation_id": CID,
            "step_index": 90,
            "state": state,
            "step_type": "tool",
            "tool_name": "run_command",
            "tool_info": {
                "name": "run_command",
                "parameters": {"CommandLine": "sleep 63"},
            },
        }
        line = {"event": "step_update", "step_update": update}
        return f"out:{json.dumps(line)}\n"

    path = chat.tmp_path / "agy.script"
    steps = step("ACTIVE") + (step("DONE") if ended else "")
    path.write_text(path.read_text().replace("wait_go:", f"{steps}wait_go:", 1))

    async def script():
        yield chat.msg("/cancel", 12)
        await chat.until(lambda: _cancelled(chat) and _marked(chat) is not ended)
        chat.go()
        yield chat.msg("TWO", 13)
        await chat.until(lambda: _last_is(chat, "TWO"))
        assert _noted(_prompts(chat)[-1]) is not ended

    await chat.drive(script, mode="full", warm=chat.warm, queue_two=False)


def test_interrupted_result_keeps_the_cut_off_work_in_mind() -> None:
    """A warm agy still reports its ``interrupted`` turn after a /cancel, which
    closes the open command."""
    from tests.test_antigravity_errors import _INIT, _replay, _result

    active = {
        "step_index": 2,
        "state": "ACTIVE",
        "step_type": "tool",
        "tool_name": "run_command",
        "tool_info": {"name": "run_command", "parameters": {"CommandLine": "sleep 9"}},
    }
    line = json.dumps({"event": "step_update", "step_update": active})
    end = _result("ERROR", error="interrupted")
    assert _replay([_INIT, line, end])[1].unanswered is True
    assert _replay([_INIT, end])[1].unanswered is False


async def test_new_starts_without_the_note(chat: Any) -> None:
    _script(chat, stop_before='"step_type":"agent_response"')

    async def script():
        yield chat.msg("/new", 12)
        await chat.until(lambda: _marked(chat))
        chat.go()
        yield chat.msg("TWO", 13)
        await chat.until(lambda: _last_is(chat, "TWO"))
        assert not _noted(_prompts(chat)[-1])
        argv = json.loads(chat.record.read_text())["argv"]
        assert not any(arg.startswith("--conversation") for arg in argv)

    await chat.drive(script, mode="full", warm=chat.warm, queue_two=False)


@pytest.mark.parametrize("chat", [True], ids=["warm"], indirect=True)
@pytest.mark.parametrize(
    "stop_before",
    ['"step_type":"user_input"', '"step_type":"agent_response"'],
    ids=["written", "started"],
)
async def test_a_cancelled_live_follow_up_is_covered_too(
    chat: Any,
    stop_before: str,
) -> None:
    """The #1765 case: /cancel just after an answer, with the follow-up
    already written into the warm process."""
    _script(chat, stop_before=stop_before, turn=1)

    async def script():
        await chat.until(lambda: _answered(chat, 1))
        yield chat.msg("TWO", 11)
        await chat.until(lambda: _last_is(chat, "TWO"))
        await anyio.sleep(0.1)
        yield chat.msg("/cancel", 12)
        await chat.until(lambda: _marked(chat))
        chat.go()
        yield chat.msg("THREE", 13)
        await chat.until(lambda: _last_is(chat, "THREE"))
        assert _noted(_prompts(chat)[-1]) and len(_prompts(chat)) == 1

    await chat.drive(script, mode="full", warm=True, queue_two=False)


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from untether.utils.paths import reset_run_base_dir, set_run_base_dir

    project = tmp_path / "proj"
    project.mkdir()
    monkeypatch.setenv("UNTETHER_FAKE_AGY_RECORD", str(tmp_path / "record.json"))
    token = set_run_base_dir(project)
    yield tmp_path / "untether.toml"
    reset_run_base_dir(token)


def _sent(config: Path) -> str:
    record = json.loads((config.parent / "record.json").read_text())
    return json.loads(record["stdin"])["message"]["content"]


async def _run(config: Path, resume: ResumeToken) -> CompletedEvent:
    """One run in a fresh runner: what a restart leaves is the file."""
    runner = AntigravityRunner(antigravity_cmd=str(FAKE_AGY), config_path=config)
    events = [evt async for evt in runner.run("TWO", resume)]
    assert isinstance(events[-1], CompletedEvent)
    return events[-1]


@pytest.mark.parametrize("continued", [False, True])
async def test_the_mark_survives_a_restart_and_continue(
    config: Path, monkeypatch: pytest.MonkeyPatch, continued: bool
) -> None:
    script = config.parent / "a.script"
    script.write_text(
        (FIXTURES / "warm_two_turns.script").read_text().split("turn:\n")[0]
    )
    monkeypatch.setenv("UNTETHER_FAKE_AGY_SCRIPT", str(script))
    CancelledStore(config.with_name(CANCELLED_FILENAME)).set(CID, True)
    resume = ResumeToken(engine="antigravity", value=CID)
    if continued:

        async def resolve(_self: Any) -> tuple[ResumeToken, None]:
            return resume, None

        monkeypatch.setattr(AntigravityRunner, "_resolve_continue", resolve)
        resume_arg = ResumeToken(engine="antigravity", value="", is_continue=True)
    else:
        resume_arg = resume
    assert (await _run(config, resume_arg)).ok
    assert _noted(_sent(config))
    assert (await _run(config, resume)).ok
    assert not _noted(_sent(config))


async def test_a_failed_run_is_not_a_cancelled_one(
    config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UNTETHER_FAKE_AGY_SCENARIO", "invalid_model")
    resume = ResumeToken(engine="antigravity", value=CID)
    assert (await _run(config, resume)).ok is False
    assert CID not in CancelledStore(config.with_name(CANCELLED_FILENAME))


async def test_compact_keeps_the_note_for_the_next_prompt(config: Path) -> None:
    """agy's own command must reach it as it is."""
    store = config.with_name(CANCELLED_FILENAME)
    CancelledStore(store).set(CID, True)
    runner = AntigravityRunner(antigravity_cmd="agy", config_path=config)
    resume = ResumeToken(engine="antigravity", value=CID)
    state = runner.new_state("/compact", resume)
    line = runner.stdin_payload("/compact", resume, state=state)
    assert json.loads(line or b"")["message"]["content"] == "/compact"
    assert state.cancel_noted is False and CID in CancelledStore(store)


def test_store_is_bounded_and_forgiving(tmp_path: Path) -> None:
    from untether.utils import antigravity_state

    path = tmp_path / CANCELLED_FILENAME
    path.write_text("not json")
    store = CancelledStore(path)
    assert "a" not in store
    for n in range(antigravity_state._MAX_CANCELLED + 2):
        store.set(f"c{n}", True)
    assert "c0" not in store and "c2" in CancelledStore(path)
    store.set("c2", False)
    assert "c2" not in CancelledStore(path)


async def test_a_mark_that_cannot_be_saved_still_counts(
    config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full disk: kept in memory, seen by the runner a config reload puts in
    place, written with the next change, and merged with the file."""
    from untether.utils import antigravity_state

    path = config.with_name(CANCELLED_FILENAME)
    CancelledStore(path).set("other", True)
    write = antigravity_state.atomic_write_json

    def full(*_a: Any, **_k: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(antigravity_state, "atomic_write_json", full)
    runner = AntigravityRunner(antigravity_cmd="agy", config_path=config)
    state = runner.new_state("ONE", ResumeToken(engine="antigravity", value=CID))
    state.unanswered = True
    with structlog.testing.capture_logs() as logs:
        runner._note_cancelled_prompt(state)
    (marked,) = [e for e in logs if e["event"].endswith("cancelled_prompt.marked")]
    assert marked["saved"] is False
    assert any(e["event"] == "antigravity.state.save_failed" for e in logs)
    assert CancelledStore(path).set("other", False) is False  # a failed removal too
    store = CancelledStore(path)
    assert CID in store and "other" not in store
    assert "other" in path.read_text() and CID not in path.read_text()

    # Someone else's change on disk is kept when ours goes in at last.
    write(path, {"version": 1, "conversations": ["other", "theirs"]})
    monkeypatch.setattr(antigravity_state, "atomic_write_json", write)
    assert store.set("new", True) is True
    saved = json.loads(path.read_text())["conversations"]
    assert sorted(saved) == sorted(["theirs", CID, "new"])
    assert not antigravity_state._UNSAVED_CANCELLED[path]
