"""#1194: a cancelled run logs ``subprocess.exit`` on every engine.

``manage_subprocess(log_teardown_exit=True)`` (#1062) logs the exit of a
process the teardown stopped, because a cancelled run never reaches its own
exit line. Claude's runner spawns on its own path and dropped it, so its
cancelled runs looked like leaked sessions in spawn/exit audits.

#1744: a live session stopped while its answer is being sent is closed at a
``yield`` once its process has gone, which logged no exit at all.
"""

from __future__ import annotations

import ast
import signal
import sys
from pathlib import Path
from typing import Any

import anyio
import pytest
from structlog.testing import capture_logs

from tests import test_codex_app_server_runner as codex_fake
from tests.test_antigravity_live import _runner as agy_runner
from tests.test_codex_app_server_turns import _live_runner as codex_runner
from tests.test_live_session_harness import FAKE_CLI, _LiveRunner
from untether.model import CompletedEvent, ResumeToken
from untether.runner_bridge import _close_runner_events
from untether.runners import antigravity as agy
from untether.runners.claude import ClaudeRunner
from untether.utils.subprocess import signal_pid_group

project = codex_fake.project
gate_calls = codex_fake.gate_calls

SRC = Path(__file__).resolve().parents[1] / "src" / "untether"


def test_1194_every_engine_spawn_logs_its_teardown_exit() -> None:
    """Every function that logs ``subprocess.spawn`` and spawns through
    ``manage_subprocess(`` (Claude's own path and the shared runner every other
    engine uses) passes ``log_teardown_exit=True``, so a future ``run_impl``
    override can't drop it again. Helper probes (agy ``mcp list``, the agy
    quota probe) log no spawn, so they stay silent and the spawn/exit audit
    stays balanced."""
    sites: list[str] = []
    missing: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        if path.relative_to(SRC).as_posix() == "utils/subprocess.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            nodes = list(ast.walk(fn))
            spawns = [
                n
                for n in nodes
                if isinstance(n, ast.Call)
                and getattr(n.func, "id", getattr(n.func, "attr", None))
                == "manage_subprocess"
            ]
            logs_spawn = any(
                isinstance(n, ast.Constant) and n.value == "subprocess.spawn"
                for n in nodes
            )
            if not spawns or not logs_spawn:
                continue
            for call in spawns:
                label = f"{path.relative_to(SRC)}:{call.lineno}"
                sites.append(label)
                flag = next(
                    (k for k in call.keywords if k.arg == "log_teardown_exit"), None
                )
                if flag is None or getattr(flag.value, "value", None) is not True:
                    missing.append(label)
    assert any(s.startswith("runners/claude.py") for s in sites), sites
    assert any(s.startswith("runner.py") for s in sites), sites
    assert not missing, f"spawns without log_teardown_exit=True: {missing}"


@pytest.mark.anyio
async def test_1194_cancelled_claude_run_logs_teardown_exit(tmp_path: Path) -> None:
    fake = tmp_path / "claude"
    fake.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(60)\n")
    fake.chmod(0o755)
    runner = ClaudeRunner(claude_cmd=str(fake))

    async def drive() -> None:
        async for _event in runner.run(
            "hi", ResumeToken(engine="claude", value="s-1194")
        ):
            pass

    with capture_logs() as logs, anyio.fail_after(20):
        async with anyio.create_task_group() as tg:
            tg.start_soon(drive)
            # Cancel once the process is up, so the teardown stops it.
            while not any(e["event"] == "subprocess.spawn" for e in logs):
                await anyio.sleep(0.05)
            tg.cancel_scope.cancel()

    exits = [e for e in logs if e["event"] == "subprocess.exit"]
    assert [e.get("reason") for e in exits] == ["teardown"]


def _live_engine(
    engine: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, ResumeToken | None]:
    """A runner that keeps its fake CLI alive after the first answer."""
    if engine == "claude":
        monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "followup")
        return _LiveRunner(
            claude_cmd=str(FAKE_CLI), permission_mode="bypassPermissions"
        ), None
    if engine == "antigravity":
        monkeypatch.setattr(agy, "_probe_agy_version", agy._run_agy_version)
        monkeypatch.setenv("UNTETHER_FAKE_AGY_WARM", "1")
        monkeypatch.setenv("UNTETHER_FAKE_AGY_SCENARIO", "warm_two_turns")
        return agy_runner(), None
    return codex_runner(codex_fake.Fake(tmp_path)), ResumeToken(
        engine="codex", value=codex_fake.THREAD
    )


@pytest.mark.anyio
@pytest.mark.parametrize("gone", [True, False], ids=["exited", "running"])
@pytest.mark.parametrize("engine", ["claude", "antigravity", "codex"])
async def test_1744_stop_while_the_answer_is_being_sent_logs_one_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    project: Path,
    gate_calls: list[str],
    engine: str,
    gone: bool,
) -> None:
    """The bridge's ``finish_delivery`` (#1732): the runner is suspended at
    the answer's ``yield`` while ``/new`` or ``/cancel`` signals its process;
    once the answer is out, the bridge closes the event stream."""
    runner, resume = _live_engine(engine, tmp_path, monkeypatch)
    with capture_logs() as logs, anyio.fail_after(20):
        events = runner.run("hi", resume)
        async for evt in events:
            if isinstance(evt, CompletedEvent):
                break
        (spawn,) = [e for e in logs if e["event"] == "subprocess.spawn"]
        if gone:
            signal_pid_group(spawn["pid"], signal.SIGTERM)
            while Path(f"/proc/{spawn['pid']}").exists():
                await anyio.sleep(0.02)
            await anyio.sleep(0.05)  # the event loop notes the exit code
        await _close_runner_events(events)

    (exit_line,) = [e for e in logs if e["event"] == "subprocess.exit"]
    assert exit_line["pid"] == spawn["pid"] and exit_line["rc"] is not None
    assert exit_line["reason"] == "teardown"


@pytest.mark.anyio
@pytest.mark.parametrize("engine", ["claude", "antigravity"])
async def test_1744_closing_after_the_exit_line_logs_no_second_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project: Path, engine: str
) -> None:
    """The CLI failed and its own exit line is out; the run is then closed at
    the error's ``yield``. (Claude's own path, and the shared runner.)"""
    fake = tmp_path / "fake-cli"
    fake.write_text(
        f"#!{sys.executable}\nimport sys\n"
        "print('1.3.1') if '--version' in sys.argv else sys.exit(3)\n"
    )
    fake.chmod(0o755)
    runner: Any
    if engine == "claude":
        runner = ClaudeRunner(claude_cmd=str(fake))
    else:
        runner = agy_runner()
        runner.antigravity_cmd = str(fake)
    with capture_logs() as logs, anyio.fail_after(20):
        events = runner.run("hi", None)
        async for evt in events:
            if isinstance(evt, CompletedEvent):
                break
        await _close_runner_events(events)

    assert [e["event"] for e in logs].count("subprocess.spawn") == 1
    (exit_line,) = [e for e in logs if e["event"] == "subprocess.exit"]
    assert exit_line["rc"] == 3 and "reason" not in exit_line
