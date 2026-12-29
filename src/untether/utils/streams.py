from __future__ import annotations

import contextlib
import re
from collections.abc import AsyncIterator, Callable
from typing import Any

import anyio
from anyio.abc import ByteReceiveStream
from anyio.streams.buffered import BufferedByteReceiveStream

from ..logging import log_pipeline

_MAX_LINE_BYTES = 10 * 1024 * 1024  # 10 MB — generous for most JSONL events
_LONG_LINE_HEAD_BYTES = 4096

_HEAD_TYPE_RE = re.compile(rb'\s*\{\s*"type"\s*:\s*"([A-Za-z0-9_./-]+)"')


class LongLine(bytes):
    """The first bytes of a line over ``_MAX_LINE_BYTES``, whose rest was read
    and dropped (#907). Not valid JSON: only the leading keys can be read."""

    size: int

    @property
    def event_type(self) -> str | None:
        """The event's ``type``, when it is the line's first key."""
        match = _HEAD_TYPE_RE.match(self)
        return match.group(1).decode() if match else None


class LineReader(BufferedByteReceiveStream):
    """Newline-delimited reads in bounded memory: a line over the limit comes
    back as a ``LongLine`` and the next read starts at the line after it. A
    cancelled read loses nothing, also in the middle of a long line."""

    _head: bytes | None = None
    _dropped: int = 0

    async def receive_line(self) -> bytes:
        while True:
            try:
                line = await self.receive_until(b"\n", _MAX_LINE_BYTES)
            except anyio.DelimiterNotFound:
                # No newline anywhere in the buffer: all of it is this line.
                part = await self.receive(len(self.buffer))
                if self._head is None:
                    self._head = part[:_LONG_LINE_HEAD_BYTES]
                self._dropped += len(part)
                continue
            if self._head is None:
                return line
            long_line = LongLine(self._head)
            long_line.size = self._dropped + len(line)
            self._head, self._dropped = None, 0
            return long_line

    async def unread(self) -> bytes:
        """What has arrived but nobody has read, for a stream whose reader has
        stopped for good."""
        rest = bytearray()
        with (
            anyio.move_on_after(0.2),
            contextlib.suppress(anyio.EndOfStream, anyio.ClosedResourceError),
        ):
            while True:
                rest += await self.receive()
        return bytes(rest)


async def iter_bytes_lines(stream: ByteReceiveStream) -> AsyncIterator[bytes]:
    reader = stream if isinstance(stream, LineReader) else LineReader(stream)
    while True:
        try:
            line = await reader.receive_line()
        except (anyio.IncompleteRead, anyio.ClosedResourceError):
            return
        yield line


_STDERR_CAPTURE_MAX = 20


async def drain_stderr(
    stream: ByteReceiveStream,
    logger: Any,
    tag: str,
    capture: list[str] | None = None,
    *,
    on_line: Callable[[str], None] | None = None,
) -> None:
    """Read stderr to EOF: log each line (pipeline level), keep the first
    ``_STDERR_CAPTURE_MAX`` in *capture*, and hand every line to *on_line*
    (opt-in, #558 phase 03). A hook that raises is logged and skipped — it
    can never stop the drain."""
    try:
        async for line in iter_bytes_lines(stream):
            if isinstance(line, LongLine):
                # A credential cut in half no longer looks like one, so
                # redaction would miss it: keep none of the text.
                text = f"[{line.size} bytes on one line, too long to read]"
            else:
                text = line.decode("utf-8", errors="replace")
            log_pipeline(
                logger,
                "subprocess.stderr",
                tag=tag,
                line=text,
            )
            if capture is not None and len(capture) < _STDERR_CAPTURE_MAX:
                capture.append(text)
            if on_line is not None:
                try:
                    on_line(text)
                except Exception as exc:  # noqa: BLE001
                    log_pipeline(
                        logger,
                        "subprocess.stderr.hook_error",
                        tag=tag,
                        error=str(exc),
                    )
    except Exception as exc:  # noqa: BLE001
        log_pipeline(
            logger,
            "subprocess.stderr.error",
            tag=tag,
            error=str(exc),
        )
