"""A prompt waits for the settings commands sent before it in its chat (#1265).

Commands run alongside message handling, and a settings change awaits a
Telegram admin lookup (#1042) and the prefs store before it lands, so a
prompt sent a second or two after ``/planmode auto`` used to run in the old
mode. A settings command registers here synchronously, in update order, when
it is dispatched (:func:`start_soon`); a prompt waits for every one still in
flight in its chat that was sent before it (:func:`wait_before`, by Telegram
message id, which only grows within a chat). A prompt sent before the command
never waits on it. The wait is bounded so a stuck command can't hold prompts.
Its project is looked up again after that wait (#1804: ``/ctx set``). A typed
settings command waits the same way before it runs (#1539), so a bare
readout such as ``/model`` shows a ``/model set`` sent just before it; taps
don't wait.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Protocol

import anyio

from .. import arrival_mode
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
# These decide whether the next message counts at all (#1875).
LISTEN_COMMANDS = frozenset({"listen", "trigger"})
WAIT_S = 15.0
# #1887: said instead of going on with the old settings.
NOT_LANDED = (
    "A settings command you sent before this is still being handled, so {}."
    " Send it again in a moment."
)

_IN_FLIGHT: dict[int, dict[int, anyio.Event]] = {}
# Those that wait behind a voice note and haven't been started.
_ANNOUNCED: set[anyio.Event] = set()
# The ones in flight that set the listen mode.
_LISTEN: set[anyio.Event] = set()


class _TaskGroup(Protocol):
    def start_soon(self, func: Callable[..., Awaitable[Any]], *args: Any) -> None: ...


def _landed(chat_id: int, message_id: int, done: anyio.Event) -> None:
    done.set()
    _LISTEN.discard(done)
    chat = _IN_FLIGHT.get(chat_id)
    if chat is not None and chat.get(message_id) is done:
        del chat[message_id]
        if not chat:
            del _IN_FLIGHT[chat_id]


def _register(chat_id: int, message_id: int, command: str | None) -> anyio.Event:
    done = _IN_FLIGHT.setdefault(chat_id, {})[message_id] = anyio.Event()
    if command in LISTEN_COMMANDS:
        _LISTEN.add(done)
    return done


def announce(
    chat_id: int, message_id: int, command: str | None = None
) -> Callable[[], None]:
    """Register a settings command that can't be started yet (it waits behind a
    voice note, #1869). Call the result once the message has been routed: one
    that wasn't started after all holds nothing."""
    done = _register(chat_id, message_id, command)
    _ANNOUNCED.add(done)

    def routed() -> None:
        if done in _ANNOUNCED:
            _ANNOUNCED.discard(done)
            _landed(chat_id, message_id, done)

    return routed


def start_soon(
    task_group: _TaskGroup,
    chat_id: int,
    message_id: int,
    func: Callable[..., Awaitable[Any]],
    *args: Any,
    wait: bool = False,
    command: str | None = None,
) -> None:
    """Start a settings command, registered before this returns.

    With *wait* (typed commands) it first waits for the chat's settings
    commands sent before it; never on itself or later ones (lower ids only).
    """
    done = _IN_FLIGHT.get(chat_id, {}).get(message_id)
    if done is not None and done in _ANNOUNCED:
        _ANNOUNCED.discard(done)
    else:
        done = _register(chat_id, message_id, command)

    async def _run() -> None:
        arrival_mode.SOURCE.set(done)  # whose writes these are (#1869)
        try:
            if wait:
                await wait_before(chat_id, message_id, waiter="command")
            await func(*args)
        finally:
            _landed(chat_id, message_id, done)

    task_group.start_soon(_run)


class Guarded:
    """A task group whose ``start_soon`` goes through :func:`start_soon`."""

    __slots__ = ("_chat_id", "_command", "_message_id", "_task_group", "_wait")

    def __init__(
        self,
        task_group: _TaskGroup,
        chat_id: int,
        message_id: int,
        *,
        wait: bool = False,
        command: str | None = None,
    ) -> None:
        self._task_group = task_group
        self._chat_id = chat_id
        self._message_id = message_id
        self._wait = wait
        self._command = command

    def start_soon(self, func: Callable[..., Awaitable[Any]], *args: Any) -> None:
        start_soon(
            self._task_group,
            self._chat_id,
            self._message_id,
            func,
            *args,
            wait=self._wait,
            command=self._command,
        )


def commands_before(
    chat_id: int, message_id: int, *, listen: bool = False
) -> list[anyio.Event]:
    """The settings commands sent before *message_id* that haven't landed
    (``listen``: only those that set the listen mode)."""
    in_flight = _IN_FLIGHT.get(chat_id, {})
    return [
        done
        for mid, done in in_flight.items()
        if mid < message_id and (not listen or done in _LISTEN)
    ]


def pending_before(chat_id: int, message_id: int, *, listen: bool = False) -> bool:
    return bool(commands_before(chat_id, message_id, listen=listen))


async def wait_before(
    chat_id: int, message_id: int, *, waiter: str = "prompt", listen: bool = False
) -> bool:
    """Wait for the chat's settings commands sent before *message_id*. False
    when one still hadn't landed after ``WAIT_S``."""
    pending = commands_before(chat_id, message_id, listen=listen)
    if not pending:
        return True
    started = anyio.current_time()
    with anyio.move_on_after(WAIT_S) as scope:
        for done in pending:
            await done.wait()
    logger.info(
        f"{waiter}.settings_wait",
        chat_id=chat_id,
        commands=len(pending),
        waited_s=round(anyio.current_time() - started, 2),
        timed_out=scope.cancelled_caught,
    )
    return not scope.cancelled_caught
