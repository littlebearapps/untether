"""A prompt waits for the settings commands sent before it in its chat (#1265).

Commands run alongside message handling, and a settings change awaits a
Telegram admin lookup (#1042) and the prefs store before it lands, so a
prompt sent a second or two after ``/planmode auto`` used to run in the old
mode. A settings command registers here synchronously, in update order, when
it is dispatched (:func:`start_soon`); a prompt waits for every one still in
flight in its chat that was sent before it (:func:`wait_before`, by Telegram
message id, which only grows within a chat). A prompt sent before the command
never waits on it. The wait is bounded so a stuck command can't hold prompts.
A typed settings command waits the same way before it runs (#1539), so a bare
readout such as ``/model`` shows a ``/model set`` sent just before it; taps
don't wait.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

import anyio

from ..logging import get_logger

logger = get_logger(__name__)

# Commands (typed or tapped) that change what the chat's next prompt runs
# with: engine, model, reasoning, permission mode, context, follow-up mode,
# listen mode, verbosity and the /config pages.
SETTINGS_COMMANDS = frozenset(
    {
        "agent",
        "config",
        "ctx",
        "listen",
        "model",
        "planmode",
        "queue",
        "reasoning",
        "steer",
        "trigger",
        "verbose",
    }
)
WAIT_S = 15.0

_IN_FLIGHT: dict[int, dict[int, anyio.Event]] = {}


class _TaskGroup(Protocol):
    def start_soon(self, func: Callable[..., Awaitable[Any]], *args: Any) -> None: ...


def start_soon(
    task_group: _TaskGroup,
    chat_id: int,
    message_id: int,
    func: Callable[..., Awaitable[Any]],
    *args: Any,
    wait: bool = False,
) -> None:
    """Start a settings command, registered before this returns.

    With *wait* (typed commands) it first waits for the chat's settings
    commands sent before it; never on itself or later ones (lower ids only).
    """
    done = anyio.Event()
    _IN_FLIGHT.setdefault(chat_id, {})[message_id] = done

    async def _run() -> None:
        try:
            if wait:
                await wait_before(chat_id, message_id, waiter="command")
            await func(*args)
        finally:
            done.set()
            chat = _IN_FLIGHT.get(chat_id)
            if chat is not None and chat.get(message_id) is done:
                del chat[message_id]
                if not chat:
                    del _IN_FLIGHT[chat_id]

    task_group.start_soon(_run)


class Guarded:
    """A task group whose ``start_soon`` goes through :func:`start_soon`."""

    __slots__ = ("_chat_id", "_message_id", "_task_group", "_wait")

    def __init__(
        self,
        task_group: _TaskGroup,
        chat_id: int,
        message_id: int,
        *,
        wait: bool = False,
    ) -> None:
        self._task_group = task_group
        self._chat_id = chat_id
        self._message_id = message_id
        self._wait = wait

    def start_soon(self, func: Callable[..., Awaitable[Any]], *args: Any) -> None:
        start_soon(
            self._task_group,
            self._chat_id,
            self._message_id,
            func,
            *args,
            wait=self._wait,
        )


def pending_before(chat_id: int, message_id: int) -> list[anyio.Event]:
    """The chat's earlier settings commands that have not yet finished."""
    return [
        done for mid, done in _IN_FLIGHT.get(chat_id, {}).items() if mid < message_id
    ]


@dataclass(slots=True)
class WaitBudget:
    """Only time waiting for settings counts, not uploads or queueing."""

    spent_s: float = 0.0


async def wait_before(
    chat_id: int,
    message_id: int,
    *,
    waiter: str = "prompt",
    budget: WaitBudget | None = None,
) -> None:
    """Wait for the chat's settings commands sent before *message_id*."""
    pending = pending_before(chat_id, message_id)
    remaining = WAIT_S - (budget.spent_s if budget is not None else 0.0)
    if not pending or remaining <= 0:
        return
    started = anyio.current_time()
    with anyio.move_on_after(remaining) as scope:
        for done in pending:
            await done.wait()
    elapsed = anyio.current_time() - started
    if budget is not None:
        budget.spent_s += elapsed
    logger.info(
        f"{waiter}.settings_wait",
        chat_id=chat_id,
        commands=len(pending),
        waited_s=round(elapsed, 2),
        timed_out=scope.cancelled_caught,
    )
