"""#1781: a prompt over the 128 KiB argument limit, or with a NUL character,
reaches Pi and OpenCode through a real process."""

import hashlib
from pathlib import Path

import pytest

from untether.model import CompletedEvent
from untether.runners.opencode import OpenCodeRunner
from untether.runners.pi import PiRunner

_READ = "import hashlib, json, sys\np = sys.stdin.buffer.read()\n"
_PI = """
text = "%d %s" % (len(p), hashlib.sha256(p).hexdigest())
message = {"role": "assistant", "content": [{"type": "text", "text": text}],
           "stopReason": "stop"}
for e in ({"type": "session", "id": "019b2f6e-5c3a-7d41-9e8f-0a1b2c3d4e5f"},
          {"type": "agent_start"}, {"type": "message_end", "message": message},
          {"type": "agent_end", "messages": [message]}):
    print(json.dumps(e))
"""
_OPENCODE = """
text = "%d %s" % (len(p), hashlib.sha256(p).hexdigest())
sid = "ses_1781"
for e in (
    {"type": "step_start", "sessionID": sid, "part": {"type": "step-start"}},
    {"type": "text", "sessionID": sid, "part": {"type": "text", "text": text}},
    {"type": "step_finish", "sessionID": sid,
     "part": {"type": "step-finish", "reason": "stop"}},
):
    print(json.dumps(e))
"""


@pytest.mark.anyio
@pytest.mark.parametrize("engine", ["pi", "opencode"])
async def test_1781_long_prompt_with_a_nul_reaches_the_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi"))
    cli = tmp_path / "fake"
    cli.write_text(
        "#!/usr/bin/env python3\n" + _READ + (_PI if engine == "pi" else _OPENCODE)
    )
    cli.chmod(0o755)
    if engine == "pi":
        runner = PiRunner(extra_args=[], model=None, provider=None)
    else:
        runner = OpenCodeRunner()
    monkeypatch.setattr(type(runner), "command", lambda self: str(cli))
    prompt = "A\0B" + "é" * 150_000
    events = [e async for e in runner.run(prompt, None)]
    done = events[-1]
    assert isinstance(done, CompletedEvent) and done.ok, done
    sent = prompt.replace("\0", "").encode()
    assert done.answer == f"{len(sent)} {hashlib.sha256(sent).hexdigest()}"


@pytest.mark.anyio
@pytest.mark.parametrize("engine", ["pi", "opencode"])
async def test_1781_cli_that_exits_before_reading_keeps_its_own_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi"))
    cli = tmp_path / "fake"
    cli.write_text("#!/bin/sh\necho 'no such model: zz' >&2\nexit 2\n")
    cli.chmod(0o755)
    if engine == "pi":
        runner = PiRunner(extra_args=[], model=None, provider=None)
    else:
        runner = OpenCodeRunner()
    monkeypatch.setattr(type(runner), "command", lambda self: str(cli))
    events = [e async for e in runner.run("x" * 300_000, None)]
    done = events[-1]
    assert isinstance(done, CompletedEvent) and not done.ok
    assert "no such model: zz" in (done.error or "")
