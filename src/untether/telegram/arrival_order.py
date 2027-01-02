"""Keep a session scope's follow-ups in the order they arrived (#1164).

Between the forward coalescer handing a prompt over and the prompt taking its
place (queued behind its session, waiting on the chat's first start, steered
into a live run, or starting a run) there are several awaits: engine
defaults, the steer attempt and its "queued instead" notice, the stored
session lookup, the ``queued`` card. A Telegram send there takes 1-3 s in a
group, and the notice goes to only one message per run, so a later follow-up
used to overtake an earlier one and the finals came out of order.

Each prompt takes a :class:`Ticket` before its first await
(:func:`take`, in dispatch order) and waits for its turn
(:func:`wait_turn`) before any of those steps; :func:`done` hands the turn
to the next prompt once this one has its place. Scope = the chat, thread
and session owner (the per-sender key in groups), so another member's
message or another topic is never held.

A prompt keeps its turn while it waits on a first start (``first_start``):
the ones behind it would wait on the same start, and keeping the turn wakes
them in arrival order.

A prompt still in line has no ``queued`` card and isn't waiting on a first
start, so ``/cancel`` and ``/new`` reach it here (:func:`drop_waiting`): every
prompt that hasn't started its turn yet is dropped and told so when its turn
comes, like the #807 barrier's and ``first_start``'s dropped messages. One
that has started (sending its ``queued`` card, say) is out of ``/cancel``'s
sight too: when ``/cancel`` finds nothing running or queued it drops that one
as well (``in_flight``, #1727), and the prompt checks once more before it is
queued (:func:`place`). ``/new`` covers it with the scheduler's
``reset_guard`` (#1717).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any

import anyio

from ..live_sessions import topic_filter
from ..logging import get_logger
from ..utils import antigravity_plan

if TYPE_CHECKING:
    from .topics import ThreadFilter

logger = get_logger(__name__)

# ``(chat_id, thread_id, owner)``: ``drop_waiting`` matches the first two.
type Scope = tuple[Any, ...]


@dataclass(slots=True, eq=False)
class Ticket:
    scope: Scope
    turn: anyio.Event = field(default_factory=anyio.Event)
    started: bool = False
    finished: bool = False
    placed: bool = False
    dropped_by: str | None = None
    # False while the prompt may be on its way into a running turn: a drop
    # may then come too late.
    stoppable: bool = True
    # False: the answer of a button (#1922), whose own card it mustn't hold.
    message: bool = True
    # #1948: a tap that another one beat, so it's nothing that waits.
    beaten: bool = False


_LINES: dict[Scope, deque[Ticket]] = {}
# #1822: messages still on their way to a line: ``(chat_id, thread_id)``.
_ARRIVING: list[tuple[int, int | None]] = []
# #1914: of the upload this task saves: from here a stop is too late.
UPLOADED: ContextVar[Callable[[], None] | None] = ContextVar(
    "untether_uploaded", default=None
)


def arrive(chat_id: int, thread_id: int | None) -> Callable[[], None]:
    """A message was accepted whose prompt comes later (a voice note being
    transcribed, an upload being saved). Call the result once it is in line,
    or won't be (again does nothing)."""
    entry = [(chat_id, thread_id)]
    _ARRIVING.extend(entry)

    def placed() -> None:
        if entry:
            _ARRIVING.remove(entry.pop())

    return placed


def uploaded() -> None:
    """#1914: the files this task was sent are saved and nothing else is to be
    done with them, so ``/cancel`` can't drop them any more."""
    if (done := UPLOADED.get()) is not None:
        done()


def message_waiting(chat_id: int, thread_filter: ThreadFilter | None) -> bool:
    """#1822: a message in this chat (or topic) hasn't its place yet, so which
    conversation it goes to isn't known. One that was dropped and only has to
    say so doesn't count."""
    scopes = [
        *_ARRIVING,
        *(
            (scope[0], scope[1])
            for scope, line in _LINES.items()
            if any(
                t.message and (t.dropped_by is None or not t.stoppable) for t in line
            )
        ),
    ]
    return any(
        chat == chat_id and (thread_filter is None or thread_filter(thread))
        for chat, thread in scopes
    )


def note_message(chat_id: int, thread_id: int | None) -> None:
    """#1925: a prompt was accepted, so no plan there approves itself now."""

    def in_topic(plan_thread: int | None) -> bool:
        here = topic_filter(chat_id, plan_thread)
        return here is None or here(thread_id)

    antigravity_plan.note_message(chat_id, in_topic)


def take(scope: Scope, *, message: bool = True) -> Ticket:
    """Join ``scope``'s line. Call it before the prompt's first await."""
    ticket = Ticket(scope=scope, message=message)
    if message:
        note_message(scope[0], scope[1])
    line = _LINES.setdefault(scope, deque())
    line.append(ticket)
    if line[0] is ticket:
        ticket.turn.set()
    return ticket


@dataclass(slots=True)
class _Answer:
    ticket: Ticket
    superseded: Callable[[], bool]


# #1922: the tapped answer that this task is about to queue.
_ANSWER: ContextVar[_Answer | None] = ContextVar("untether_answer", default=None)
# #1948: called once the tapped answer this task handles is queued, or won't be
# sent; in its job's own task, once that runs or won't.
SETTLED: ContextVar[Callable[[], object] | None] = ContextVar(
    "untether_settled", default=None
)


def take_answer(
    chat_id: int, thread_id: int | None, card: int, superseded: Callable[[], bool]
) -> Ticket:
    """#1922: ``/cancel`` and ``/new`` reach an answer tapped on *card* until it
    is queued, like a prompt that has started its turn; it holds nobody up."""
    ticket = take((chat_id, thread_id, "answer", card, object()), message=False)
    ticket.started = True
    _ANSWER.set(_Answer(ticket, superseded))
    SETTLED.set(partial(done, ticket))
    return ticket


def answer_settled() -> bool:
    """#1948: what is left to say or edit can wait long for Telegram's send
    limit, and a ``/cancel`` sent meanwhile isn't for this answer. True: its
    job was dropped before (#1955), and said."""
    settled = SETTLED.get()
    return settled is not None and settled() is True


def answer_beaten() -> None:
    """Its toast says why it isn't the answer. A stop still reaches it, in case
    the other tap gives the card up, but it has nothing to say about that."""
    if (answer := _ANSWER.get()) is not None:
        answer.ticket.beaten = True


def answer_is_beaten() -> bool:
    answer = _ANSWER.get()
    return answer is not None and answer.ticket.beaten


def answer_dropped() -> str | None:
    """The command that dropped the answer this task handles."""
    answer = _ANSWER.get()
    if answer is None:
        return None
    return "new" if answer.superseded() else answer.ticket.dropped_by


def answer_superseded() -> Callable[[], bool] | None:
    """For its job, in place of the scheduler's own ``reset_guard``: a stop
    that comes as it is queued counts too."""
    answer = _ANSWER.get()
    if answer is None:
        return None
    return lambda: answer.superseded() or answer.ticket.dropped_by is not None


def drop_answer(chat_id: int, card: int) -> bool:
    """#1922: ``/cancel`` as a reply to the card whose answer is on its way."""
    waiting = [
        ticket
        for scope, line in _LINES.items()
        if scope[0] == chat_id and scope[2:4] == ("answer", card)
        for ticket in line
        if ticket.dropped_by is None
    ]
    for ticket in waiting:
        ticket.dropped_by = "cancel"
    return not all(ticket.beaten for ticket in waiting)


def answer_dropped_notice(command: str) -> str:
    return f"🗑️ Dropped the answer you tapped just before /{command}: it wasn't sent."


async def wait_turn(ticket: Ticket | None) -> str | None:
    """Wait until every prompt that arrived earlier in the scope is done
    (no-op for an unordered prompt). Returns the command (``"cancel"`` /
    ``"new"``) that dropped the prompt while it was in line, else None."""
    if ticket is None:
        return None
    await ticket.turn.wait()
    ticket.started = True
    return ticket.dropped_by


def place(ticket: Ticket | None) -> str | None:
    """#1727: call it right before the prompt is queued. Returns the command
    that dropped it meanwhile; else None, and from here ``/cancel`` finds it
    in the queue, so :func:`drop_waiting` leaves it alone."""
    if ticket is None:
        return None
    if ticket.dropped_by is None:
        ticket.placed = True
    return ticket.dropped_by


def done(ticket: Ticket | None) -> None:
    """Leave the line (idempotent): the prompt has its place, or gave up."""
    if ticket is None or ticket.finished:
        return
    ticket.finished = True
    line = _LINES.get(ticket.scope)
    if line is None:
        return
    head = line[0] is ticket
    try:
        line.remove(ticket)
    except ValueError:
        return
    if not line:
        del _LINES[ticket.scope]
    elif head:
        line[0].turn.set()


def drop_waiting(
    chat_id: int,
    *,
    thread_filter: ThreadFilter | None,
    command: str,
    in_flight: bool = False,
) -> int:
    """Drop the prompts in this chat's (or thread's) lines that haven't
    started their turn yet (``in_flight``: or have, but have no place yet);
    each says so when its turn comes and never runs. Returns how many were
    dropped."""
    dropped = 0
    for scope, line in _LINES.items():
        if scope[0] != chat_id:
            continue
        if thread_filter is not None and not thread_filter(scope[1]):
            continue
        for ticket in line:
            if (
                (in_flight or not ticket.started)
                and not ticket.placed
                and ticket.dropped_by is None
            ):
                ticket.dropped_by = command
                dropped += not ticket.beaten
    if dropped:
        logger.info(
            "prompt.dropped_in_line",
            chat_id=chat_id,
            command=command,
            dropped=dropped,
        )
    return dropped
