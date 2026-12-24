"""The shared line reader (``utils/streams``): a line over the limit is
skipped, not fatal (#907)."""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import anyio
import pytest
from structlog.testing import capture_logs

from untether.logging import get_logger
from untether.model import (
    ActionEvent,
    CompletedEvent,
    ResumeToken,
    StartedEvent,
    UntetherEvent,
)
from untether.runner import JsonlSubprocessRunner
from untether.utils import streams
from untether.utils.streams import LineReader, LongLine, drain_stderr, iter_bytes_lines

pytestmark = pytest.mark.anyio


async def _read(chunks: list[bytes]) -> list[bytes]:
    send, receive = anyio.create_memory_object_stream[bytes](len(chunks))
    for chunk in chunks:
        send.send_nowait(chunk)
    send.close()
    return [line async for line in iter_bytes_lines(receive)]  # type: ignore[arg-type]


@pytest.mark.parametrize("chunk_size", [1, 7, 50, 64, 1000])
async def test_long_line_is_cut_and_the_next_line_is_whole(
    monkeypatch: pytest.MonkeyPatch, chunk_size: int
) -> None:
    monkeypatch.setattr(streams, "_MAX_LINE_BYTES", 50)
    monkeypatch.setattr(streams, "_LONG_LINE_HEAD_BYTES", 20)
    long = b'{"type":"agent_end","x":"' + b"y" * 300 + b'"}'
    data = b"before\n" + long + b"\n\nafter\n" + long + b"\nlast\n"
    chunks = [data[i : i + chunk_size] for i in range(0, len(data), chunk_size)]
    if chunk_size == 1000:
        # One chunk holds every newline, so nothing is ever over the limit.
        assert await _read(chunks) == data.split(b"\n")[:-1]
        return
    lines = await _read(chunks)
    assert lines == [b"before", long[:20], b"", b"after", long[:20], b"last"]
    for line in (lines[1], lines[4]):
        assert isinstance(line, LongLine)
        assert line.size == len(long)
        assert line.event_type == "agent_end"


async def test_long_line_cut_off_by_eof_ends_the_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(streams, "_MAX_LINE_BYTES", 50)
    assert await _read([b"before\n", b"x" * 60, b"x" * 60]) == [b"before"]


async def test_cancelled_read_in_a_long_line_does_not_yield_its_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex app-server's live reader is cancelled at every tick (#964)."""
    monkeypatch.setattr(streams, "_MAX_LINE_BYTES", 50)
    send, receive = anyio.create_memory_object_stream[bytes](8)
    reader = LineReader(receive)  # type: ignore[arg-type]
    await send.send(b"x" * 80)
    with anyio.move_on_after(0.01) as scope:
        await reader.receive_line()
    assert scope.cancelled_caught
    await send.send(b'tail"}\nnext\n')
    line = await reader.receive_line()
    assert isinstance(line, LongLine)
    assert line.size == 86
    assert await reader.receive_line() == b"next"
    send.close()
    receive.close()


async def test_memory_stays_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(streams, "_MAX_LINE_BYTES", 1000)
    peak = 0

    class Endless:
        left = 5000

        async def receive(self, max_bytes: int = 65536) -> bytes:
            nonlocal peak
            peak = max(peak, len(reader.buffer))
            self.left -= 1
            return b"x" * 100 if self.left else b"\n"

    reader = LineReader(Endless())  # type: ignore[arg-type]
    line = await reader.receive_line()
    assert isinstance(line, LongLine)
    assert line.size == 4999 * 100
    assert peak <= 1100


async def test_stderr_drain_reads_past_a_long_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(streams, "_MAX_LINE_BYTES", 50)
    send, receive = anyio.create_memory_object_stream[bytes](8)
    # Cut before its "@", a login no longer looks like one to the redaction.
    for chunk in (b"https://user:hunter2" + b"x" * 60, b"@host/\n", b"real error\n"):
        send.send_nowait(chunk)
    send.close()
    capture: list[str] = []
    hooked: list[str] = []
    with capture_logs() as logs:
        await drain_stderr(
            receive,  # type: ignore[arg-type]
            get_logger(),
            "test",
            capture,
            on_line=hooked.append,
        )
    assert capture == ["[86 bytes on one line, too long to read]", "real error"]
    assert hooked == capture
    assert "hunter2" not in str(logs)


class _Runner(JsonlSubprocessRunner):
    """The base runner's own long-line handling, as Codex exec, OpenCode and
    Antigravity use it."""

    engine = "dummy"

    def __init__(self, script: Path) -> None:
        self.script = script

    def command(self) -> str:
        return sys.executable

    def build_args(self, prompt: str, resume: Any, *, state: Any) -> list[str]:
        return [str(self.script)]

    def translate(
        self, data: Any, *, state: Any, resume: Any, found_session: Any
    ) -> list[UntetherEvent]:
        token = ResumeToken(engine="dummy", value="s1")
        if data["type"] == "init":
            return [StartedEvent(engine="dummy", resume=token, title="dummy")]
        return [
            CompletedEvent(engine="dummy", ok=True, answer=data["text"], resume=token)
        ]


async def _run(runner: _Runner) -> AsyncIterator[UntetherEvent]:
    async for evt in runner.run_impl("hi", None):
        yield evt


async def test_real_over_limit_line_keeps_the_run_and_its_answer(
    tmp_path: Path,
) -> None:
    """One real line over 10 MB through a real pipe, at the shipped limit."""
    script = tmp_path / "fake.py"
    script.write_text(
        "import sys\n"
        "w = sys.stdout.write\n"
        """w('{"type":"init"}\\n')\n"""
        """w('{"type":"tool_result","data":"' + 'x' * (11 * 1024 * 1024) + '"}\\n')\n"""
        """w('{"type":"result","text":"the answer"}\\n')\n"""
    )
    with capture_logs() as logs, anyio.fail_after(30):
        events = [evt async for evt in _run(_Runner(script))]
    assert [type(e) for e in events] == [StartedEvent, ActionEvent, CompletedEvent]
    assert events[1].action.title == (
        "Skipped an event from dummy that was too long to read"
    )
    assert events[1].action.detail == {}
    assert events[2].answer == "the answer"
    (event,) = [e for e in logs if e["event"] == "runner.jsonl.line_too_long"]
    assert event["event_type"] == "tool_result"
    assert event["bytes"] > 11 * 1024 * 1024
    assert event["log_level"] == "warning"


async def test_long_line_without_a_leading_type() -> None:
    assert LongLine(b'{"id":1,"type":"x"').event_type is None
