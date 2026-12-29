"""#1930: a prompt cancelled before Claude answered it isn't carried out later.

Claude Code saves a prompt before the model sees it, and the next turn may
carry it out although the run was stopped; so may work it had put off until a
background task ended (2.1.358). The next prompt starts with Untether's note.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import anyio
import pytest

from untether.model import CompletedEvent, ResumeToken
from untether.runners import claude as claude_mod
from untether.runners.claude import CANCELLED_PROMPT_NOTE, ClaudeRunner
from untether.utils.antigravity_state import CancelledStore

pytestmark = pytest.mark.anyio

SID = "11111111-2222-3333-4444-555555555555"
TOKEN = ResumeToken(engine="claude", value=SID)

# One turn per user line; the line's last word says what it does.
FAKE = f"""#!{sys.executable}
import json, os, sys
if "--help" in sys.argv: sys.exit()
def emit(**o): print(json.dumps({{"session_id": "{SID}", **o}}), flush=True)
def says(*blocks):
    emit(type="assistant", message={{"id": "m", "role": "assistant", "model": "x",
                                    "content": list(blocks)}})
for line in sys.stdin:
    row = json.loads(line)
    if row["type"] != "user": continue
    prompt = row["message"]["content"]
    if uuid := row.get("uuid"):
        emit(type="command_lifecycle", command_uuid=uuid, state="started")
    with open(__file__ + ".log", "a") as fh: fh.write(json.dumps(prompt) + "\\n")
    emit(type="system", subtype="init", cwd=os.getcwd(), model="x", tools=[],
         permissionMode="default")
    word = prompt.split()[-1]
    if word == "HANG": continue
    if word == "THINK":
        says({{"type": "thinking", "thinking": "hm", "signature": "s"}}); continue
    says({{"type": "text", "text": "on it"}})
    if word == "WORK": continue
    if word in ("STEERED", "ABORTED"):  # a second line joins this turn
        late = json.loads(sys.stdin.readline())["uuid"]
        aborted = word == "ABORTED"
        emit(type="result", subtype="success", is_error=False, duration_ms=9,
             duration_api_ms=9, num_turns=1, result="ok", total_cost_usd=0.1,
             **({{"terminal_reason": "aborted_streaming"}} if aborted else {{}}))
        emit(type="command_lifecycle", command_uuid=late,
             state="cancelled" if aborted else "completed")
        continue
    if word == "BACKGROUND":
        task = {{"task_id": "t1", "tool_use_id": "u1"}}
        says({{"type": "tool_use", "id": "u1", "name": "Bash",
              "input": {{"command": "sleep 9", "run_in_background": True}}}})
        emit(type="system", subtype="task_started", description="sleep",
             task_type="local_bash", **task)
        emit(type="system", subtype="background_tasks_changed",
             tasks=[{{**task, "status": "running", "description": "sleep"}}])
    emit(type="result", subtype="success", is_error=False, duration_ms=9,
         duration_api_ms=9, num_turns=1, result="ok", total_cost_usd=0.1)
    if word == "WAKE":
        emit(type="system", subtype="init", cwd=os.getcwd(), model="x", tools=[],
             permissionMode="default")
"""


class Chat:
    def __init__(self, folder: Path) -> None:
        self.cli = folder / "fake"
        self.cli.write_text(FAKE)
        self.cli.chmod(0o755)
        self.store = folder / claude_mod._CANCELLED_FILE

    @property
    def prompts(self) -> list[str]:
        log = Path(f"{self.cli}.log")
        return [json.loads(x) for x in log.read_text().splitlines()]

    @property
    def marked(self) -> bool:
        return SID in CancelledStore(self.store)

    async def send(
        self, prompt: str, *, resume: Any = TOKEN, stop: str = "", then: Any = None
    ) -> None:
        """A run, by a new runner each time (a restart). *stop*: ``cut``, the
        run is cancelled; else a close with that reason. "": it idles out."""
        runner = ClaudeRunner(claude_cmd=str(self.cli), permission_mode="default")
        runner._live_poll_s = 0.05
        runner._live_close_grace_s = runner._live_close_sigint_grace_s = 0.2
        word = prompt.split()[-1]
        waits = word in ("HANG", "THINK", "WORK", "WAKE", "STEERED", "ABORTED")

        async def watch() -> None:
            while (live := claude_mod.get_live_session(SID)) is None or (
                (live.state.turn_open and not waits)
                or (
                    word in ("WORK", "STEERED", "ABORTED")
                    and not live.state.saw_assistant_output
                )
                or (word == "WAKE" and live.state.turn < 2)
            ):
                await anyio.sleep(0.01)
            await anyio.sleep(0.05)
            if then is not None:
                await then()
            if stop == "cut":
                scope.cancel()
            else:
                await claude_mod.close_live_session(SID, stop or "idle_no_tasks")

        with anyio.fail_after(10), anyio.CancelScope() as scope:
            async with anyio.create_task_group() as tg:
                tg.start_soon(watch)
                async for evt in runner.run(prompt, resume):
                    assert not isinstance(evt, CompletedEvent) or evt.ok


@pytest.fixture
def chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Chat:
    monkeypatch.setenv("UNTETHER_CONFIG_PATH", str(tmp_path / "untether.toml"))
    return Chat(tmp_path)


@pytest.mark.parametrize("first", ["please HANG", "please THINK"])
async def test_the_next_prompt_says_so_once(chat: Chat, first: str) -> None:
    """The first turn of a conversation, across a restart (new runner)."""
    await chat.send(first, resume=None, stop="cut")
    assert chat.marked
    await chat.send("one")
    await chat.send("two")
    assert chat.prompts == [first, f"{CANCELLED_PROMPT_NOTE}\n\none", "two"]
    assert not chat.marked


async def test_the_note_stays_due_until_claude_has_started_on_it(chat: Chat) -> None:
    await chat.send("please HANG", resume=None, stop="cut")
    await chat.send("again HANG", stop="cut")
    await chat.send("/context")  # must reach the CLI as it is
    assert chat.marked
    await chat.send("one")
    noted = [p.startswith(CANCELLED_PROMPT_NOTE) for p in chat.prompts]
    assert noted == [False, True, False, True]


@pytest.mark.parametrize("stop", ["cut", "cancel", "new", "options_changed"])
async def test_what_was_to_follow_background_work(chat: Chat, stop: str) -> None:
    """The #1926 comments: *when it stops, write the file*, then /cancel. A
    settings change stops the work too, but the user didn't cancel it."""
    await chat.send("BACKGROUND", resume=None, stop=stop)
    assert chat.marked == (stop != "options_changed")


async def test_a_restart_cancels_nothing(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("untether.shutdown.is_shutting_down", lambda: True)
    await chat.send("please HANG", resume=None, stop="cut")
    assert not chat.marked


async def test_a_wake_turn_stopped_before_it_acts(chat: Chat) -> None:
    """The background task has ended: nothing is live any more, but Claude
    hasn't done yet what it had promised for then."""
    await chat.send("then WAKE", resume=None, stop="cancel")
    assert chat.marked


async def test_a_follow_up_in_the_open_session_gets_the_note(chat: Chat) -> None:
    """Behind a slash command, which goes without it."""

    async def two_more() -> None:
        for text in ("one", "two"):
            assert await claude_mod.inject_when_idle(SID, text, command_uuid=text)
            await anyio.sleep(0.3)

    await chat.send("please HANG", resume=None, stop="cut")
    await chat.send("/context", then=two_more)
    assert chat.prompts[1:] == ["/context", f"{CANCELLED_PROMPT_NOTE}\n\none", "two"]
    assert not chat.marked


async def test_a_prompt_claude_was_working_on_is_covered_too(chat: Chat) -> None:
    """2 of 6 went on with the rest of its steps after the next prompt; 0 of 10
    with the note. A prompt that was finished gets none."""
    await chat.send("please WORK", resume=None, stop="cut")
    assert chat.marked
    await chat.send("again WORK", stop="cut")  # told, begun on, and cancelled
    assert chat.marked
    await chat.send("one", stop="cancel")
    assert not chat.marked
    await chat.send("two")
    noted = [p.startswith(CANCELLED_PROMPT_NOTE) for p in chat.prompts]
    assert noted == [False, True, True, False]


@pytest.mark.parametrize("word", ["STEERED", "ABORTED"])
async def test_a_steer_reported_after_the_result(chat: Chat, word: str) -> None:
    """The CLI says what became of it only then. A finished turn stays finished,
    an interrupted one doesn't become so."""

    async def steer() -> None:
        assert await claude_mod.steer_into_session(SID, "also", command_uuid="s") == (
            "steered"
        )
        await anyio.sleep(0.3)

    await chat.send("please HANG", resume=None, stop="cut")
    await chat.send(f"then {word}", stop="cancel", then=steer)
    assert chat.marked == (word == "ABORTED")


async def test_continue_gets_the_note_too(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    await chat.send("please HANG", resume=None, stop="cut")
    monkeypatch.setattr(claude_mod, "_continue_target", lambda _cwd: SID)
    await chat.send("one", resume=ResumeToken("claude", "", is_continue=True))
    assert chat.prompts[-1] == f"{CANCELLED_PROMPT_NOTE}\n\none"


@pytest.mark.parametrize("why", ["cancel", "max_elapsed", None])
def test_an_interrupted_turn_whose_process_then_ends_by_itself(
    chat: Chat, why: str | None
) -> None:
    """``live_sessions = false``: no close and no cancelled run, only the stop."""
    state = claude_mod.ClaudeStreamState()
    state.unfinished, state.interrupt_reason = True, why
    ClaudeRunner()._note_cancelled_prompt(state, SID, cut_off=False)
    assert chat.marked is (why is not None)
