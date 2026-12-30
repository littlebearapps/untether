from __future__ import annotations

import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, Protocol

import anyio

from .context import RunContext
from .logging import get_logger
from .model import ResumeToken
from .transport import ChannelId, MessageId, MessageRef, ThreadId

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class FreshStart:
    """#1839: a message that starts a new conversation, queued only so that it
    can be held. ``key``: its queue (it has no session yet); ``start`` takes
    over from there, with the job's card."""

    key: str
    start: Callable[[MessageRef | None], None]


@dataclass(frozen=True, slots=True)
class ThreadJob:
    chat_id: ChannelId
    user_msg_id: MessageId
    text: str
    resume_token: ResumeToken
    context: RunContext | None = None
    thread_id: ThreadId | None = None
    session_key: tuple[int, int | None] | None = None
    progress_ref: MessageRef | None = None
    # #1717: True once a ``/new`` has reached the job's chat/thread since its
    # message arrived (see ``ThreadScheduler.reset_guard``).
    superseded: Callable[[], bool] | None = field(default=None, compare=False)
    # When Untether received the message (``time.monotonic()``).
    received_at: float = field(default_factory=time.monotonic, compare=False)
    # ``resume_token`` then only names the engine.
    fresh: FreshStart | None = field(default=None, compare=False)
    # False: one message to another conversation than the topic's own (#1829).
    save_topic: bool = field(default=True, compare=False)
    # #1922: the card of a tapped answer. The answer has no queued card, so
    # /cancel finds it there.
    answers: MessageRef | None = field(default=None, compare=False)

    @property
    def listed_as(self) -> MessageRef | None:
        """The card it can be cancelled from while it waits."""
        return self.progress_ref or self.answers


@dataclass(slots=True)
class JobHold:
    """Why a queued job has to wait for someone (see ``HoldJob``)."""

    # Names the hold: a go-ahead carries the ``since`` its card showed, and
    # covers that hold only.
    since: float
    until: float  # a message received after this lets the queue go on
    note: str  # markdown
    # Called once someone has let the queue go on.
    acknowledge: Callable[[], None] = lambda: None
    # Called once a card with ``note`` is known to be in the chat.
    shown: Callable[[], None] = lambda: None


@dataclass(slots=True)
class InjectCancel:
    """#935: the cancel token of a job being offered to a live session.

    ``inject_when_idle`` can hold a job for a whole turn. The job stays
    listed (cancellable from its queued card) until the injector calls
    :meth:`claim` immediately before writing it; ``cancel_queued`` refuses a
    claimed job (``cancelled`` then only drops it if the write fails). Both are
    synchronous, so exactly one of them wins."""

    cancelled: bool = False
    claimed: bool = False

    def claim(self) -> bool:
        if not self.cancelled:
            self.claimed = True
        return self.claimed


RunJob = Callable[[ThreadJob], Awaitable[None]]
# #776: returns True when the job was delivered into a live engine process
# (so it must not also be run via --resume). Called as
# ``inject(job, cancel=InjectCancel())`` (#935).
InjectJob = Callable[..., Awaitable[bool]]
# Asked just before a queued job starts: None lets it run.
HoldJob = Callable[[ThreadJob], Awaitable[JobHold | None]]
# Shows a hold on a job's queued card, unless the job isn't waiting any more
# by then (the predicate). Returns the card when it had to send one (the job
# had none, or its card couldn't be edited).
ShowHeld = Callable[
    [ThreadJob, JobHold, Callable[[], bool]], Awaitable[MessageRef | None]
]


ThreadFilter = Callable[[ThreadId | None], bool]


class TaskGroup(Protocol):
    def start_soon(
        self, func: Callable[..., Awaitable[object]], *args: Any
    ) -> None: ...


class ThreadScheduler:
    def __init__(
        self,
        *,
        task_group: TaskGroup,
        run_job: RunJob,
        inject_job: InjectJob | None = None,
        hold_job: HoldJob | None = None,
        show_held: ShowHeld | None = None,
    ) -> None:
        self._task_group = task_group
        self._run_job = run_job
        self._inject_job = inject_job
        self._hold_job = hold_job
        self._show_held = show_held
        self._live_pump_interval_s = 0.25
        self._lock = anyio.Lock()
        self._pending_by_thread: dict[str, deque[ThreadJob]] = {}
        self._queued_by_progress: dict[tuple[ChannelId, MessageId], ThreadJob] = {}
        # #1082: jobs a worker has taken off the queue but holds until the
        # session's previous run is done. Still listed in
        # ``_queued_by_progress``, so /cancel can drop them from their card.
        self._held: set[tuple[ChannelId, MessageId]] = set()
        # #935: jobs being offered to the injector, also still listed in
        # ``_queued_by_progress``; /cancel sets the token.
        self._injecting: dict[tuple[ChannelId, MessageId], InjectCancel] = {}
        self._active_threads: set[str] = set()
        self._busy_until: dict[str, anyio.Event] = {}
        # #1164: jobs taken off the queue that haven't started yet (being
        # offered to the live session, or held behind the previous run).
        self._unstarted: dict[str, int] = {}
        # Run anyway: each ``JobHold.since`` it was tapped for, per queue.
        self._go_ahead: dict[str, set[float]] = {}
        # #1717: the latest ``/new`` per chat and thread scope.
        self._resets = 0
        self._last_reset: dict[
            tuple[ChannelId, bool, ThreadId | None], tuple[int, ThreadFilter | None]
        ] = {}

    @staticmethod
    def thread_key(token: ResumeToken) -> str:
        return f"{token.engine}:{token.value}"

    @classmethod
    def _key(cls, job: ThreadJob) -> str:
        return job.fresh.key if job.fresh else cls.thread_key(job.resume_token)

    def is_waiting(self, key: str) -> bool:
        """A job of this queue hasn't started."""
        return bool(self._pending_by_thread.get(key)) or bool(self._unstarted.get(key))

    def has_unstarted(self, token: ResumeToken) -> bool:
        """#1164: a job for ``token``'s session is queued or taken but not
        yet running. A later follow-up must queue behind it, not steer into
        the current run ahead of it. Derived from the queue itself, so it
        can't stick."""
        return self.is_waiting(self.thread_key(token))

    def is_idle(self) -> bool:
        """No session's worker is running or about to run a job. A finite
        poller waits for this before shutting down (#1298)."""
        return not self._active_threads

    def _mark_unstarted(self, key: str, delta: int) -> None:
        count = self._unstarted.get(key, 0) + delta
        if count > 0:
            self._unstarted[key] = count
        else:
            self._unstarted.pop(key, None)

    async def note_thread_known(self, token: ResumeToken, done: anyio.Event) -> None:
        key = self.thread_key(token)
        async with self._lock:
            current = self._busy_until.get(key)
            if current is None or current.is_set():
                self._busy_until[key] = done
        self._task_group.start_soon(self._clear_busy, key, done)

    async def enqueue(self, job: ThreadJob) -> None:
        key = self._key(job)
        async with self._lock:
            queue = self._pending_by_thread.get(key)
            if queue is None:
                queue = deque()
                self._pending_by_thread[key] = queue
            queue.append(job)
            if job.listed_as is not None:
                progress_key = (job.chat_id, job.listed_as.message_id)
                self._queued_by_progress[progress_key] = job
            if key in self._active_threads:
                return
            self._active_threads.add(key)
        self._task_group.start_soon(self._thread_worker, key)

    async def enqueue_resume(
        self,
        chat_id: ChannelId,
        user_msg_id: MessageId,
        text: str,
        resume_token: ResumeToken,
        context: RunContext | None = None,
        thread_id: ThreadId | None = None,
        session_key: tuple[int, int | None] | None = None,
        progress_ref: MessageRef | None = None,
        superseded: Callable[[], bool] | None = None,
        received_at: float | None = None,
        fresh: FreshStart | None = None,
        save_topic: bool = True,
        answers: MessageRef | None = None,
    ) -> None:
        """``superseded`` (#1717): the :meth:`reset_guard` taken when the
        message arrived; ``received_at``: when that was. Default: now."""
        await self.enqueue(
            ThreadJob(
                chat_id=chat_id,
                user_msg_id=user_msg_id,
                text=text,
                resume_token=resume_token,
                context=context,
                thread_id=thread_id,
                session_key=session_key,
                progress_ref=progress_ref,
                superseded=superseded or self.reset_guard(chat_id, thread_id),
                received_at=time.monotonic() if received_at is None else received_at,
                fresh=fresh,
                save_topic=save_topic,
                answers=answers,
            )
        )

    def reset_guard(
        self, chat_id: ChannelId, thread_id: ThreadId | None
    ) -> Callable[[], bool]:
        """#1717: a predicate that turns True once a later ``/new`` covers
        this chat and thread. ``drop_for_new`` only sees jobs in the queue; a
        message still on its way there, or a job just taken off it and not
        yet a running task, carries this instead."""
        taken = self._resets

        def superseded() -> bool:
            return any(
                count > taken
                and chat == chat_id
                and (thread_filter is None or thread_filter(thread_id))
                for (chat, *_), (count, thread_filter) in self._last_reset.items()
            )

        return superseded

    def drop_for_new(
        self,
        chat_id: ChannelId,
        *,
        thread_filter: ThreadFilter | None = None,
        thread_id: ThreadId | None = None,
    ) -> list[ThreadJob]:
        """#1717: ``/new`` drops the chat's (#826: or thread's) queued jobs
        and marks everything older as superseded. Returns the dropped jobs so
        the caller can close their cards.

        Sync, so nothing runs between this and ``/new`` cancelling the running
        tasks; no critical section under ``_lock`` awaits."""
        self._resets += 1
        scope = (chat_id, thread_filter is not None, thread_id)
        self._last_reset[scope] = (self._resets, thread_filter)
        dropped: list[ThreadJob] = []
        for job in self.queued_for_chat(chat_id, thread_filter=thread_filter):
            assert job.listed_as is not None
            if self._drop_listed((chat_id, job.listed_as.message_id)) is not None:
                dropped.append(job)
        # Jobs with no queued card (its send failed, or an approved plan).
        for queue in self._pending_by_thread.values():
            for job in list(queue):
                if job.chat_id == chat_id and (
                    thread_filter is None or thread_filter(job.thread_id)
                ):
                    queue.remove(job)
                    dropped.append(job)
        return dropped

    def queued_for_chat(
        self,
        chat_id: ChannelId,
        *,
        thread_filter: ThreadFilter | None = None,
    ) -> list[ThreadJob]:
        """Return queued jobs for a specific chat (sync, for cancel fallback).

        #826: ``thread_filter`` (when given) keeps only jobs whose
        ``thread_id`` it accepts; ``None`` = the whole chat.
        """
        return [
            job
            for job in self._queued_by_progress.values()
            if job.chat_id == chat_id
            and job.listed_as is not None
            and (thread_filter is None or thread_filter(job.thread_id))
        ]

    async def cancel_queued(
        self, chat_id: ChannelId, progress_msg_id: MessageId
    ) -> ThreadJob | None:
        key = (chat_id, progress_msg_id)
        # #1948: at once, or the job could begin during the wait for the lock.
        if (job := self._drop_listed(key)) is not None:
            return job
        async with self._lock:  # one just being queued
            return self._drop_listed(key)

    def drop_if_unwritten(self, chat_id: ChannelId, progress_msg_id: MessageId) -> None:
        """#1867: the job being written is cancelled with its session; if the
        write fails, it isn't put back to run."""
        if (token := self._injecting.get((chat_id, progress_msg_id))) is not None:
            token.cancelled = True

    def drop_unwritten_answers(
        self, chat_id: ChannelId, *, thread_filter: ThreadFilter | None
    ) -> None:
        """#1948: the same for tapped answers being written to their session,
        for a ``/cancel`` that isn't a reply to one."""
        for job in self.queued_for_chat(chat_id, thread_filter=thread_filter):
            assert job.listed_as is not None
            token = self._injecting.get((chat_id, job.listed_as.message_id))
            if job.answers is not None and token is not None and token.claimed:
                token.cancelled = True

    def begin(self, job: ThreadJob) -> bool:
        """#1948: a tapped answer has no card for its run, so it stays listed for
        /cancel and /new until that run is a running task: called in the same
        step. False: dropped before, and said."""
        if job.answers is None or job.listed_as is None:
            return True
        key = (job.chat_id, job.listed_as.message_id)
        self._held.discard(key)
        return self._queued_by_progress.pop(key, None) is not None

    def _drop_listed(
        self, progress_key: tuple[ChannelId, MessageId]
    ) -> ThreadJob | None:
        token = self._injecting.get(progress_key)
        if token is not None and token.claimed:
            return None  # #935: being written into the live session
        job = self._queued_by_progress.pop(progress_key, None)
        if job is None:
            return None
        if token is not None:
            token.cancelled = True  # #935: the injector drops it
            return job
        if progress_key in self._held:
            # #1082: the worker sees it gone and never runs it.
            self._held.discard(progress_key)
            return job
        thread_key = self._key(job)
        queue = self._pending_by_thread.get(thread_key)
        if queue is None:
            return None
        try:
            queue.remove(job)
        except ValueError:
            return None
        if not queue:
            self._pending_by_thread.pop(thread_key, None)
        return job

    async def _clear_busy(self, key: str, done: anyio.Event) -> None:
        await done.wait()
        async with self._lock:
            if self._busy_until.get(key) is done:
                self._busy_until.pop(key, None)

    async def _start(self, key: str, job: ThreadJob) -> None:
        """#1822: "not started yet" ends in the same step as the run begins."""
        self._mark_unstarted(key, -1)
        if job.fresh is not None:
            job.fresh.start(job.progress_ref)
        else:
            await self._run_job(job)

    async def _run_job_with_live_pump(self, key: str, job: ThreadJob) -> None:
        """Run ``job``; meanwhile offer the thread's next queued jobs to the
        injector (#776).

        A live engine run lasts until its session closes, so awaiting it
        alone would hold every later follow-up for the same session behind it
        — exactly the jobs that should go *into* that live session.
        """
        if self._inject_job is None:
            await self._start(key, job)
            return
        async with anyio.create_task_group() as tg:
            finished = anyio.Event()

            async def run() -> None:
                try:
                    await self._start(key, job)
                finally:
                    finished.set()

            tg.start_soon(run)
            tg.start_soon(self._live_pump, key, finished)

    async def _live_pump(self, key: str, finished: anyio.Event) -> None:
        while not finished.is_set():
            with anyio.move_on_after(self._live_pump_interval_s):
                await finished.wait()
            if finished.is_set():
                return
            async with self._lock:
                queue = self._pending_by_thread.get(key)
                if not queue:
                    continue
                job = queue.popleft()
                token = self._take_for_inject(job)
                self._mark_unstarted(key, 1)
            # Shielded: once a job is taken off the queue it is either written
            # into the live session or put back — never lost, never run twice
            # (#935: or dropped, cancelled from its card before the write).
            with anyio.CancelScope(shield=True):
                try:
                    if await self._offer(key, job, token) is False:
                        # Not injectable right now (not live yet / closing):
                        # keep FIFO order and look again next tick.
                        async with self._lock:
                            if self._unhold(job):
                                self._pending_by_thread.setdefault(
                                    key, deque()
                                ).appendleft(job)
                finally:
                    self._mark_unstarted(key, -1)

    def _take_for_inject(self, job: ThreadJob) -> InjectCancel:
        """#935: under ``_lock``, as the job leaves its queue — it stays
        listed for /cancel until the injector claims it."""
        token = InjectCancel()
        if job.listed_as is not None:
            self._injecting[(job.chat_id, job.listed_as.message_id)] = token
        return token

    async def _offer(
        self, key: str, job: ThreadJob, token: InjectCancel
    ) -> bool | None:
        """Offer ``job`` to the injector: True = written into the live
        session, False = not injectable now (``job`` is held: see
        :meth:`_unhold`), None = cancelled from its queued card before the
        write (#935)."""
        inject = self._inject_job
        assert inject is not None
        injected = False
        try:
            # #1717: a job /new superseded goes to ``run_job``, which drops it.
            injected = (
                job.fresh is None
                and not (job.superseded and job.superseded())
                and await inject(job, cancel=token)
            )
        except Exception:  # noqa: BLE001 — fall back to resume
            logger.warning("scheduler.inject_failed", key=key, exc_info=True)
            injected = False
        finally:
            if job.listed_as is not None:
                progress_key = (job.chat_id, job.listed_as.message_id)
                with anyio.CancelScope(shield=True):
                    async with self._lock:
                        self._injecting.pop(progress_key, None)
                        if injected or token.cancelled:
                            self._queued_by_progress.pop(progress_key, None)
                        else:
                            self._held.add(progress_key)
        if injected or not token.cancelled:
            return bool(injected)
        logger.info(
            "scheduler.injecting_job_dropped",
            chat_id=job.chat_id,
            progress_message_id=job.listed_as.message_id
            if job.listed_as is not None
            else None,
        )
        return None

    def _unhold(self, job: ThreadJob) -> bool:
        """Under ``_lock``: take ``job`` out of the held set (#1082). False =
        cancelled from its queued card meanwhile; it must not run."""
        if job.listed_as is None:
            return True
        progress_key = (job.chat_id, job.listed_as.message_id)
        if progress_key in self._held:
            self._held.discard(progress_key)
            return True
        logger.info(
            "scheduler.held_job_dropped",
            chat_id=job.chat_id,
            progress_message_id=job.listed_as.message_id,
        )
        return False

    async def _clear_to_run(
        self, key: str, job: ThreadJob, done: anyio.Event | None
    ) -> bool:
        """Wait until ``job`` (held) needs a run of its own: no live session
        takes it and the session's previous run is over. False = written into
        the live session (#776), or cancelled from its queued card, where it
        stays listed all the while (#935, #1082), and after a True.

        #1805: while the previous run goes on, the job is offered again every
        tick, as :meth:`_live_pump` does for a run this worker started: a
        session that can't take it (settings changed) closes once idle."""
        while True:
            if self._inject_job is not None:
                async with self._lock:
                    if not self._unhold(job):
                        return False
                    token = self._take_for_inject(job)
                if await self._offer(key, job, token) is not False:
                    return False
            if done is not None:
                with anyio.move_on_after(
                    float("inf")
                    if self._inject_job is None
                    else self._live_pump_interval_s
                ):
                    await done.wait()
            if done is None or done.is_set():
                return True

    async def _hold_back(self, key: str, job: ThreadJob) -> bool | None:
        """Put ``job`` back and stop ``key``'s worker while the queue has to
        wait. It restarts with the next :meth:`enqueue` (a job received after
        ``JobHold.until`` lets the queue go on, in order) or with
        :meth:`release_held`. Held jobs stay listed for /cancel and /new, as
        ``job`` does while it's being decided. None = it was dropped then."""

        def superseded() -> bool:
            return job.superseded is not None and job.superseded()

        hold = None
        if self._hold_job is not None and not superseded():
            hold = await self._hold_job(job)
        async with self._lock:
            if not self._unhold(job):
                return None
            queue = self._pending_by_thread.get(key, deque())
            # Read here: the tap can come while this worker is checking (#1803).
            tapped = hold is not None and hold.since in self._go_ahead.get(key, ())
            if hold is not None and tapped:
                hold.shown()  # on this very card
            if (
                hold is None
                or superseded()
                or tapped
                or any(j.received_at > hold.until for j in (job, *queue))
            ):
                if hold is not None and not superseded():
                    hold.acknowledge()
                if job.listed_as is not None:
                    listed = (job.chat_id, job.listed_as.message_id)
                    if job.answers is not None:
                        self._held.add(listed)  # until ``begin``
                    else:
                        self._queued_by_progress.pop(listed, None)
                return False
            queue.appendleft(job)
            self._pending_by_thread[key] = queue
            held = list(queue)
            self._active_threads.discard(key)
        logger.warning(
            "scheduler.jobs_held", key=key, chat_id=job.chat_id, count=len(held)
        )
        for waiting in held if self._show_held is not None else ():
            if waiting not in queue:
                continue  # cancelled or started meanwhile
            card = await self._show_held(
                waiting, hold, partial(self._is_queued, key, waiting)
            )
            if card is None:
                continue
            async with self._lock:
                if waiting in queue:
                    listed = replace(waiting, progress_ref=card)
                    queue[queue.index(waiting)] = listed
                    if waiting.listed_as is not None:  # couldn't be edited
                        self._queued_by_progress.pop(
                            (waiting.chat_id, waiting.listed_as.message_id), None
                        )
                    self._queued_by_progress[(waiting.chat_id, card.message_id)] = (
                        listed
                    )
        return True

    def _is_queued(self, key: str, job: ThreadJob) -> bool:
        return job in self._pending_by_thread.get(key, ())

    async def release_held(
        self, chat_id: ChannelId, progress_msg_id: MessageId, since: float
    ) -> bool:
        """Run anyway: start the held queue the card belongs to; ``since`` is
        the :class:`JobHold` the card showed (another one holds the queue
        again). False when the card's job isn't waiting any more."""
        async with self._lock:
            job = self._queued_by_progress.get((chat_id, progress_msg_id))
            if job is None:
                return False
            key = self._key(job)
            self._go_ahead.setdefault(key, set()).add(since)
            if key in self._active_threads:
                return True  # a newer message already restarted it
            self._active_threads.add(key)
        self._task_group.start_soon(self._thread_worker, key)
        return True

    async def _thread_worker(self, key: str) -> None:
        try:
            while True:
                async with self._lock:
                    done = self._busy_until.get(key)
                    queue = self._pending_by_thread.get(key)
                    if not queue:
                        self._pending_by_thread.pop(key, None)
                        self._active_threads.discard(key)
                        self._go_ahead.pop(key, None)
                        return
                    job = queue.popleft()
                    if job.listed_as is not None:
                        self._held.add((job.chat_id, job.listed_as.message_id))
                    self._mark_unstarted(key, 1)

                run = False
                try:
                    # #776: a follow-up for a session whose process is still
                    # live goes into that process (queued until its turn
                    # ends) instead of waiting for it to exit and resuming.
                    if not await self._clear_to_run(key, job, done):
                        continue
                    held = await self._hold_back(key, job)
                    if held:
                        return
                    if held is None:
                        continue
                    run = True
                finally:
                    if not run:
                        self._mark_unstarted(key, -1)

                try:
                    await self._run_job_with_live_pump(key, job)
                except Exception as exc:
                    logger.exception(
                        "scheduler.job_failed",
                        key=key,
                        tag=job.resume_token.engine,
                        chat_id=job.chat_id,
                        user_msg_id=job.user_msg_id,
                        error=str(exc),
                        error_type=exc.__class__.__name__,
                    )
        except BaseException:
            # Each return above has already done this under the lock; doing
            # it again here could drop the mark of a worker started since.
            self._active_threads.discard(key)
            raise
