from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import anyio

from ..logging import get_logger
from ..transport import message_kind
from .client_api import RetryAfter

logger = get_logger(__name__)

#: #1411: an edit that changes approval buttons (``message_kind("keyboard")``)
#: goes before the tap's feedback send and the push delete.
KEYBOARD_PRIORITY = -1
SEND_PRIORITY = 0
#: #1921: a "queued" card's first edit as its run or turn begins. The card's
#: later edits wait for it, those with approval buttons too.
STARTING_PRIORITY = 1
DELETE_PRIORITY = 2
EDIT_PRIORITY = 3


class _Superseded:
    """Sentinel result for an op the outbox intentionally dropped *before*
    dispatch — replaced by a newer same-key op, dropped ahead of a
    delete/replace, or dropped on a ``RetryAfter`` requeue collision — as
    opposed to one that was sent and failed. Distinct from ``None`` (a real
    transport failure) so the edit path can tell a benign coalesced edit apart
    from a genuine ``editMessageText`` failure (#598)."""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debug aid only
        return "SUPERSEDED"


#: Shared singleton; compare with ``is``. Ops that opt in (edits set
#: ``superseded_result=SUPERSEDED``) receive this instead of ``None`` when the
#: outbox drops them before dispatch. Other ops default to ``None`` so the
#: send/delete return contracts are unchanged.
SUPERSEDED = _Superseded()


@dataclass(slots=True)
class OutboxOp:
    execute: Callable[[], Awaitable[Any]]
    priority: int
    queued_at: float
    chat_id: int | None
    label: str | None = None
    #: #823: the caller's ``message_kind`` at enqueue, re-applied on the
    #: worker task so the request's error lines name the surface.
    kind: str | None = None
    #: Result handed to this op's waiter when the outbox drops it before
    #: dispatch (supersede / drop_pending / retry-after collision). Defaults to
    #: ``None``; edit ops set it to ``SUPERSEDED`` so a coalesced edit is not
    #: misread as a transport failure (#598).
    superseded_result: Any = None
    #: #1286: called when the outbox fails this op without it ever reaching
    #: Telegram (closed, flush timeout, fatal worker error, or a 429 requeue
    #: at close), so a final can still be kept for redelivery. Never called
    #: for a superseded op: a newer op took its place.
    on_dropped: Callable[[], None] | None = None
    on_abandoned: Callable[[object], Awaitable[None]] | None = None
    abandoned: bool = False
    abandoned_cleanup_started: bool = False
    done: anyio.Event = field(default_factory=anyio.Event)
    result: Any = None

    def set_result(self, result: Any) -> None:
        if self.done.is_set():
            return
        self.result = result
        self.done.set()

    def drop(self) -> None:
        """Fail an op that never reached Telegram (#1286)."""
        if self.done.is_set():
            return
        if self.on_dropped is not None:
            try:
                self.on_dropped()
            except Exception:  # noqa: BLE001 — shutdown must carry on
                logger.warning(
                    "outbox.on_dropped.failed", label=self.label, exc_info=True
                )
        self.set_result(None)


class TelegramOutbox:
    def __init__(
        self,
        *,
        interval_for_chat: Callable[[int | None], float],
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
        on_error: Callable[[OutboxOp, Exception], None] | None = None,
        on_outbox_error: Callable[[Exception], None] | None = None,
    ) -> None:
        self._interval_for_chat = interval_for_chat
        self._clock = clock
        self._sleep = sleep
        self._on_error = on_error
        self._on_outbox_error = on_outbox_error
        self._pending: dict[Hashable, OutboxOp] = {}
        self._cond = anyio.Condition()
        self._start_lock = anyio.Lock()
        self._closed = False
        self._tg: TaskGroup | None = None
        self._next_at: dict[int | None, float] = {}
        self.retry_at = 0.0

    async def ensure_worker(self) -> None:
        async with self._start_lock:
            if self._tg is not None or self._closed:
                return
            self._tg = await anyio.create_task_group().__aenter__()
            self._tg.start_soon(self.run)

    async def enqueue(self, *, key: Hashable, op: OutboxOp, wait: bool = True) -> Any:
        if self._tg is None and not self._closed:
            await self.ensure_worker()
        # #1642: a final's caller may already be cancelled (its delivery bound),
        # and takes this part as queued either way (#928). Queueing is immediate,
        # never the network, so it is not cut short.
        with anyio.CancelScope(shield=op.kind == "final"):
            async with self._cond:
                if self._closed:
                    logger.warning(
                        "outbox.enqueue.closed", label=op.label, chat_id=op.chat_id
                    )
                    op.drop()
                    return op.result
                previous = self._pending.get(key)
                if previous is not None:
                    logger.debug(
                        "outbox.enqueue.superseded",
                        label=op.label,
                        chat_id=op.chat_id,
                        prev_label=previous.label,
                    )
                    op.queued_at = previous.queued_at
                    # #1411: a plain repaint replacing a queued keyboard edit
                    # carries the new buttons too, so it keeps the keyboard's slot.
                    op.priority = min(op.priority, previous.priority)
                    previous.set_result(previous.superseded_result)
                self._pending[key] = op
                self._cond.notify()
        if not wait:
            return None
        try:
            await op.done.wait()
        except anyio.get_cancelled_exc_class():
            if op.on_abandoned is not None:
                with anyio.CancelScope(shield=True):
                    await self._abandon(key=key, op=op)
            raise
        return op.result

    async def _abandon(self, *, key: Hashable, op: OutboxOp) -> None:
        # Picking a pending operation and abandoning it share this lock, so
        # either it is dropped before dispatch or its result has one owner.
        async with self._cond:
            if self._pending.get(key) is op:
                self._pending.pop(key)
                op.drop()
                self._cond.notify_all()
                return
            op.abandoned = True
            done = op.done.is_set()
        if done:
            await self._finish_abandoned(op)

    async def _finish_abandoned(self, op: OutboxOp) -> None:
        if op.on_abandoned is None:
            return
        async with self._cond:
            if op.abandoned_cleanup_started:
                return
            op.abandoned_cleanup_started = True
        try:
            await op.on_abandoned(op.result)
        except Exception:  # noqa: BLE001 - the outbox must keep draining
            logger.warning(
                "outbox.abandoned_cleanup.failed", label=op.label, exc_info=True
            )

    async def drop_pending(self, *, key: Hashable) -> None:
        async with self._cond:
            pending = self._pending.pop(key, None)
            if pending is not None:
                pending.set_result(pending.superseded_result)
            self._cond.notify()

    async def flush(self, *, timeout: float = 5.0) -> None:  # noqa: ASYNC109
        """#559: best-effort drain of queued sends before shutdown.

        Unlike :meth:`close`, this does NOT stop the worker — it gives the
        running worker up to ``timeout`` seconds to pick up and dispatch any
        queued ops (e.g. an agent's final message queued during a self-restart)
        instead of letting :meth:`close`'s ``fail_pending()`` drop them. Any op
        still queued when the timeout expires is failed, exactly as before.
        Bounded so it can never hang shutdown.
        """
        import anyio

        pending_count = len(self._pending)
        if pending_count == 0 or self._closed:
            return
        logger.info("outbox.flush.start", pending_count=pending_count, timeout=timeout)
        with anyio.move_on_after(timeout):
            while True:
                async with self._cond:
                    # Ops the worker is mid-dispatch on have already left
                    # _pending; an empty queue means everything was picked up.
                    if not self._pending or self._closed:
                        break
                await anyio.sleep(0.05)
        remaining = len(self._pending)
        if remaining > 0:
            logger.warning("outbox.flush.timeout", remaining=remaining)
            async with self._cond:
                self.fail_pending()
                self._cond.notify_all()
        else:
            logger.info("outbox.flush.done")

    async def close(self) -> None:
        pending_count = len(self._pending)
        logger.info("outbox.closing", pending_count=pending_count)
        async with self._cond:
            self._closed = True
            self.fail_pending()
            self._cond.notify_all()
        if self._tg is not None:
            await self._tg.__aexit__(None, None, None)
            self._tg = None
        logger.info("outbox.closed")

    def fail_pending(self) -> None:
        count = len(self._pending)
        if count > 0:
            logger.warning("outbox.fail_pending", count=count)
        for pending in list(self._pending.values()):
            pending.drop()
        self._pending.clear()

    def _pick_ready(self, now: float) -> tuple[Hashable, OutboxOp] | None:
        """Pick the highest-priority, oldest-queued op whose chat is not blocked."""
        best: tuple[Hashable, OutboxOp] | None = None
        best_key: tuple[int, float] | None = None
        for key, op in self._pending.items():
            if self._next_at.get(op.chat_id, 0.0) > now:
                continue
            candidate = (op.priority, op.queued_at)
            if best_key is None or candidate < best_key:
                best = (key, op)
                best_key = candidate
        return best

    def _earliest_unblock(self) -> float | None:
        """Earliest time any pending op's chat becomes ready."""
        earliest: float | None = None
        for op in self._pending.values():
            t = self._next_at.get(op.chat_id, 0.0)
            if earliest is None or t < earliest:
                earliest = t
        return earliest

    async def execute_op(self, op: OutboxOp) -> Any:
        try:
            with message_kind(op.kind):
                return await op.execute()
        except Exception as exc:
            if isinstance(exc, RetryAfter):
                logger.info(
                    "outbox.op.retry_after",
                    label=op.label,
                    chat_id=op.chat_id,
                    retry_after=exc.retry_after,
                )
                raise
            logger.error(
                "outbox.op.failed",
                label=op.label,
                kind=op.kind,
                chat_id=op.chat_id,
                error=str(exc),
                error_type=exc.__class__.__name__,
            )
            if self._on_error is not None:
                self._on_error(op, exc)
            return None

    async def sleep_until(self, deadline: float) -> None:
        delay = deadline - self._clock()
        if delay > 0:
            await self._sleep(delay)

    async def run(self) -> None:
        logger.info("outbox.worker.started")
        cancel_exc = anyio.get_cancelled_exc_class()
        try:
            while True:
                async with self._cond:
                    while not self._pending and not self._closed:
                        await self._cond.wait()
                    if self._closed and not self._pending:
                        return
                if self._clock() < self.retry_at:
                    await self.sleep_until(self.retry_at)
                    continue
                async with self._cond:
                    if self._closed and not self._pending:
                        return
                    now = self._clock()
                    picked = self._pick_ready(now)
                    if picked is not None:
                        key, op = picked
                        self._pending.pop(key, None)
                if picked is None:
                    earliest = self._earliest_unblock()
                    if earliest is not None and earliest > self._clock():
                        await self.sleep_until(earliest)
                    continue
                started_at = self._clock()
                try:
                    result = await self.execute_op(op)
                except RetryAfter as exc:
                    self.retry_at = max(self.retry_at, self._clock() + exc.retry_after)
                    async with self._cond:
                        if op.abandoned:
                            op.drop()
                        elif self._closed:
                            logger.warning(
                                "outbox.retry_after.closed",
                                label=op.label,
                                chat_id=op.chat_id,
                            )
                            op.drop()
                        elif key not in self._pending:
                            self._pending[key] = op
                            self._cond.notify()
                        else:
                            logger.debug(
                                "outbox.retry_after.superseded",
                                label=op.label,
                                chat_id=op.chat_id,
                            )
                            op.set_result(op.superseded_result)
                    continue
                logger.debug(
                    "outbox.op.completed",
                    label=op.label,
                    chat_id=op.chat_id,
                    elapsed_ms=round((self._clock() - op.queued_at) * 1000, 1),
                )
                self._next_at[op.chat_id] = started_at + self._interval_for_chat(
                    op.chat_id
                )
                op.set_result(result)
                if op.abandoned:
                    await self._finish_abandoned(op)
        except cancel_exc:
            logger.debug("outbox.worker.cancelled")
            return
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "outbox.worker.fatal",
                error=str(exc),
                error_type=exc.__class__.__name__,
                pending_count=len(self._pending),
            )
            async with self._cond:
                self._closed = True
                self.fail_pending()
                self._cond.notify_all()
            if self._on_outbox_error is not None:
                self._on_outbox_error(exc)
            return


if TYPE_CHECKING:
    from anyio.abc import TaskGroup
else:
    TaskGroup = object
