"""#1931, #1936: Claude and Antigravity look up the conversation a ``/continue``
resumes. From then on it is that run's: never two processes on one conversation,
whoever comes first. Real runners, with a wrapper round the fake CLIs that notes
a second process on the conversation."""

from __future__ import annotations

import os
import re
import uuid
from pathlib import Path
from typing import Any

import anyio
import pytest
import structlog

import untether.runner as runner_module
from tests.telegram_fakes import FakeTransport
from tests.test_antigravity_live import CID, FAKE_AGY, FIXTURES, _last_run
from tests.test_antigravity_subprocess import (  # noqa: F401
    _real_version_probe,
    project,
)
from tests.test_live_session_lifecycle import (
    _TIMINGS,
    FAKE_CLI,
    SID,
    _env_cleanup,  # noqa: F401
    _LiveRunner,
    _message,
    _settings,
    _transcripts,
    quarantine,  # noqa: F401
)
from untether import arrival_mode
from untether.markdown import MarkdownPresenter
from untether.model import CompletedEvent, ResumeToken
from untether.runner import PRESPAWN_BLOCKED_KEY
from untether.runner_bridge import (
    ExecBridgeConfig,
    IncomingMessage,
    handle_message,
)
from untether.runners import antigravity as agy_mod
from untether.runners import claude as claude_mod
from untether.runners.antigravity import AntigravityRunner
from untether.runners.run_options import EngineRunOptions
from untether.utils.antigravity_state import CancelledStore
from untether.utils.paths import (
    get_run_channel_id,
    reset_run_channel_id,
    set_run_channel_id,
)

pytestmark = pytest.mark.anyio

_WRAPPER = """#!/bin/sh
trap : INT TERM
case "$*" in
  *={sid}*)
    echo run >> {log}
    mkdir {busy} 2>/dev/null || echo overlap >> {log}
    "{cli}" "$@"; rc=$?
    rmdir {busy} 2>/dev/null
    exit $rc;;
esac
exec "{cli}" "$@"
"""


def _wrap(tmp_path: Path, cli: Path, sid: str) -> Path:
    script = tmp_path / "cli"
    script.write_text(
        _WRAPPER.format(
            cli=cli, sid=sid, log=tmp_path / "log", busy=tmp_path / "in-use"
        )
    )
    script.chmod(0o755)
    return script


@pytest.fixture(params=["claude", "antigravity"])
def engine(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    project: Path,  # noqa: F811
    quarantine: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, ResumeToken]:
    """A runner whose /continue resumes the returned conversation."""
    if request.param == "claude":
        _transcripts(tmp_path, monkeypatch, project, "older", SID)
        _settings(monkeypatch)
        monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "followup")
        cli = _wrap(tmp_path, FAKE_CLI, SID)
        runner: Any = _LiveRunner(
            claude_cmd=str(cli), permission_mode="bypassPermissions"
        )
        for name, value in _TIMINGS.items():
            setattr(runner, name, value)
        return runner, ResumeToken(engine="claude", value=SID)
    script = tmp_path / "one.script"
    turns = (FIXTURES / "warm_two_turns.script").read_text().split("turn:\n")
    script.write_text(re.sub(r"sleep:.*", "sleep:0.1", turns[0]))
    monkeypatch.setenv("UNTETHER_FAKE_AGY_SCRIPT", str(script))
    monkeypatch.setenv("UNTETHER_FAKE_AGY_TIME_SCALE", "1")
    _last_run(project, CID)
    cli = _wrap(tmp_path, FAKE_AGY, CID)
    runner = AntigravityRunner(antigravity_cmd=str(cli), live_sessions=False)
    return runner, ResumeToken(engine="antigravity", value=CID)


@pytest.mark.parametrize("continue_first", [True, False])
async def test_a_run_keeps_its_turn_over_a_mode_change(
    engine: tuple[Any, ResumeToken],
    continue_first: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1915: the chat gets a stricter mode as its /continue is about to start,
    and a message for the same conversation waits behind it, or the other way
    round. The first one is prepared again and still goes first, with the one note (#1930, #1926) that
    an earlier message was cancelled."""
    runner, plain = engine
    again = ResumeToken(engine=plain.engine, value="", is_continue=True)
    transport = FakeTransport()
    first_ready = anyio.Event()
    contended = anyio.Event()
    starts: list[int] = []
    lock_for = runner.lock_for

    def observe_lock(token: ResumeToken) -> anyio.Semaphore:
        lock = lock_for(token)
        if get_run_channel_id() == 2 and token == plain and lock.value == 0:
            contended.set()
        return lock

    monkeypatch.setattr(runner, "lock_for", observe_lock)

    async def at_start(chat_id: int, _thread: Any, _engine: str, _options: Any) -> Any:
        starts.append(chat_id)
        if len(starts) == 1:
            first_ready.set()
            await contended.wait()  # chat 2 has tried the same session lock
            return EngineRunOptions(permission_mode="plan"), "Runs in plan mode"
        return None

    monkeypatch.setattr(arrival_mode, "_AT_START", at_start)
    if plain.engine == "claude":
        marks = CancelledStore(tmp_path / "marks.json")
        monkeypatch.setattr(claude_mod, "_cancelled_prompts", lambda: marks)
    else:
        runner.config_path = tmp_path / "untether.toml"
        marks = runner._cancelled()
    marks.set(plain.value, True)

    async def one(chat_id: int, token: ResumeToken) -> None:
        reset = set_run_channel_id(chat_id)
        try:
            await handle_message(
                ExecBridgeConfig(
                    transport=transport,
                    presenter=MarkdownPresenter(),
                    final_notify=True,
                ),
                runner=runner,
                incoming=IncomingMessage(channel_id=chat_id, message_id=10, text="go"),
                resume_token=token,
                running_tasks={},
            )
        finally:
            reset_run_channel_id(reset)

    with anyio.fail_after(40), structlog.testing.capture_logs() as logs:
        async with anyio.create_task_group() as tg:
            tg.start_soon(one, 1, again if continue_first else plain)
            await first_ready.wait()
            tg.start_soon(one, 2, plain if continue_first else again)

        # A /continue can meet a live Claude turn or time out waiting for
        # the lock. Only resend chat 2's refused /continue, once both runs
        # have ended. A resume by id must always wait.
        engine_mod = claude_mod if plain.engine == "claude" else agy_mod
        if not continue_first and any(
            c["channel_id"] == 2 and engine_mod.CONTINUE_BUSY_TEXT in c["message"].text
            for c in transport.send_calls
        ):
            assert starts == [1, 1]
            await one(2, again)
    assert starts == [1, 1, 2]
    assert sum(e["event"] == "runner.start" for e in logs) == 2
    assert (tmp_path / "log").read_text().split() == ["run", "run"]
    finals = [
        c["channel_id"] for c in transport.send_calls if "done" in c["message"].text
    ]
    assert finals == [1, 2]
    assert sum(e["event"].endswith("cancelled_prompt.noted") for e in logs) == 1
    assert plain.value not in marks
    assert not runner_module._FOLDER_RUNS
    assert runner.lock_for(plain).value == 1


async def test_a_retry_stays_on_the_claimed_conversation(
    engine: tuple[Any, ResumeToken],
    project: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1915: another conversation becomes the newest one while the /continue is
    prepared again in a stricter mode. The process still opens the first."""
    runner, plain = engine
    again = ResumeToken(engine=plain.engine, value="", is_continue=True)
    other = str(uuid.uuid4())
    tries = 0

    async def check(_engine: str) -> None:
        nonlocal tries
        tries += 1
        if tries > 1:
            return
        if plain.engine == "claude":
            (claimed,) = tmp_path.glob(f"config/projects/*/{SID}.jsonl")
            _message(claimed.with_stem(other), 200, project)
            assert claude_mod._continue_target(project) == other
        else:
            _last_run(project, other)
        raise arrival_mode.StricterMode(None, "")

    monkeypatch.setattr(arrival_mode, "check_start", check)
    with structlog.testing.capture_logs() as logs, runner_module.hold_over_retry():
        with pytest.raises(arrival_mode.StricterMode):
            [e async for e in runner.run("go", again)]
        with anyio.fail_after(40):
            events = [e async for e in runner.run("go", again)]
    assert tries == 2
    (args,) = [e["args"] for e in logs if e["event"] == "runner.start"]
    assert any(arg.endswith(f"={plain.value}") for arg in args)
    assert not any(other in arg for arg in args)
    assert events[-1].ok and events[-1].resume == plain
    assert runner.lock_for(plain).value == 1


async def test_locks_hold_across_a_config_reload(
    engine: tuple[Any, ResumeToken],
) -> None:
    """The reload puts a new runner in place; the old one's run goes on."""
    runner, plain = engine
    fresh = type(runner)(**{f"{plain.engine}_cmd": "x"})
    async with runner.lock_for(plain):
        assert fresh.claim_session(plain) is False
    assert fresh.claim_session(plain) is True


async def _both(
    runner: Any, first: ResumeToken, second: ResumeToken, gap: float
) -> list[CompletedEvent]:
    done: dict[str, CompletedEvent] = {}

    async def one(name: str, token: ResumeToken) -> None:
        async for evt in runner.run(name, token):
            if isinstance(evt, CompletedEvent):
                done[name] = evt

    with anyio.fail_after(40):
        async with anyio.create_task_group() as tg:
            tg.start_soon(one, "first", first)
            await anyio.sleep(gap)
            tg.start_soon(one, "second", second)
    return [done["first"], done["second"]]


@pytest.mark.parametrize("gap", [0.0, 0.05, 0.3])
@pytest.mark.parametrize(
    "order", ["two /continue", "/continue last", "/continue first"]
)
async def test_never_two_processes_on_one_conversation(
    engine: tuple[Any, ResumeToken],
    order: str,
    gap: float,
    tmp_path: Path,
) -> None:
    runner, plain = engine
    again = ResumeToken(engine=plain.engine, value="", is_continue=True)
    first = plain if order == "/continue last" else again
    second = plain if order == "/continue first" else again
    ends = await _both(runner, first, second, gap)

    log = (tmp_path / "log").read_text().split()
    assert "overlap" not in log
    answered = [e for e in ends if e.ok]
    assert ends[0].ok and len(answered) == log.count("run")
    for end in ends:  # the other one ran after it, or says why it didn't
        assert end.ok or (end.usage or {}).get(PRESPAWN_BLOCKED_KEY)
    if order == "/continue first":
        assert len(answered) == 2  # an ordinary message waits, never refused
    assert not os.path.exists(tmp_path / "in-use")


@pytest.mark.usefixtures("project")
async def test_the_claude_retry_remembers_the_conversation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second lookup that finds nothing (a file that can't be read just then)
    doesn't turn it into a plain ``--continue``, which would clash with itself."""
    looks = iter([SID, None])
    monkeypatch.setattr(claude_mod, "_continue_target", lambda _cwd: next(looks))
    changes = iter([arrival_mode.StricterMode(None, ""), None])

    async def check(_engine: str) -> None:
        if (change := next(changes)) is not None:
            raise change

    def launch(*_: Any, **__: Any) -> Any:
        raise RuntimeError("launched")

    monkeypatch.setattr(arrival_mode, "check_start", check)
    monkeypatch.setattr(claude_mod, "manage_subprocess", launch)
    runner = _LiveRunner(claude_cmd=str(FAKE_CLI), permission_mode="plan")
    again = ResumeToken(engine="claude", value="", is_continue=True)
    with structlog.testing.capture_logs() as logs, runner_module.hold_over_retry():
        with pytest.raises(arrival_mode.StricterMode):
            [e async for e in runner.run("go", again)]
        assert runner.lock_for(ResumeToken(engine="claude", value=SID)).value == 0
        with pytest.raises(RuntimeError, match="launched"):
            [e async for e in runner.run("go", again)]
    (args,) = [e["args"] for e in logs if e["event"] == "runner.start"]
    assert f"--resume={SID}" in args and "--continue" not in args
    assert not runner_module._FOLDER_RUNS
