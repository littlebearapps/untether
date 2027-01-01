"""A prompt waits for the settings commands sent before it in its chat (#1265).

Commands run alongside message handling, and a settings change awaits a
Telegram admin lookup (#1042) and the prefs store before it lands, so a
prompt sent a second or two after ``/planmode auto`` used to run in the old
mode. A settings command registers here synchronously, in update order, when
it is dispatched (:func:`start_soon`); a prompt waits for every one still in
flight in its chat that was sent before it (:func:`wait_before`, by Telegram
message id, which only grows within a chat). It lands with its writes, before
its reply (:func:`written`). A prompt sent before the command
never waits on it. The wait is bounded so a stuck command can't hold prompts.
Its project is looked up again after that wait (#1804: ``/ctx set``). A typed
settings command waits the same way before it runs (#1539), so a bare
readout such as ``/model`` shows a ``/model set`` sent just before it; taps
don't wait.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection
from typing import Any, Protocol

import anyio

from .. import arrival_mode
from ..logging import get_logger
from . import arrival_order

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
# The others don't change where, with what or how freely a prompt runs, so a
# wait for one of these that runs out holds nothing up.
_RUN_SETTINGS = frozenset({"agent", "config", "ctx", "model", "planmode", "reasoning"})
# #1887: said instead of going on with the old settings.
NOT_LANDED = (
    "A settings command you sent before this is still being handled, so {}."
    " Send it again in a moment."
)
NOT_HANDLED = NOT_LANDED.format("this message wasn't handled")

_IN_FLIGHT: dict[int, dict[int, anyio.Event]] = {}
# Those that wait behind a voice note and haven't been started.
_ANNOUNCED: set[anyio.Event] = set()
# Chat, message and command of each one in flight.
_COMMANDS: dict[anyio.Event, tuple[int, int, str | None]] = {}
# Those that change the permission mode, and their chat (#1915, #1916).
_MODE_CHANGES: dict[anyio.Event, int] = {}


class _TaskGroup(Protocol):
    def start_soon(self, func: Callable[..., Awaitable[Any]], *args: Any) -> None: ...


def _landed(done: anyio.Event) -> None:
    done.set()
    _MODE_CHANGES.pop(done, None)
    chat_id, message_id, _ = _COMMANDS.pop(done, (0, 0, None))
    chat = _IN_FLIGHT.get(chat_id)
    if chat is not None and chat.get(message_id) is done:
        del chat[message_id]
        if not chat:
            del _IN_FLIGHT[chat_id]


def written() -> None:
    """The settings command this task runs has done its writes, which come before
    its first message: that can wait long for Telegram's send limit, and nothing
    has to wait with it. Nothing for any other task but a tapped answer's (#1948)."""
    arrival_order.answer_settled()
    done = arrival_mode.SOURCE.get()
    if isinstance(done, anyio.Event):
        _landed(done)


def _changes_mode(command: str | None, args: str) -> bool:
    """Whether it changes the chat's permission mode, once it is through."""
    if command == "planmode":
        return args.strip().lower() != "show"
    if command != "config":
        return False
    from .commands.config import classify_config_action, parse_config_args

    return (
        parse_config_args(args)[0] == "pm"
        and classify_config_action(args) == "mutating"
    )


def _register(
    chat_id: int, message_id: int, command: str | None, args: str
) -> anyio.Event:
    done = _IN_FLIGHT.setdefault(chat_id, {})[message_id] = anyio.Event()
    _COMMANDS[done] = (chat_id, message_id, command)
    if _changes_mode(command, args):
        _MODE_CHANGES[done] = chat_id
    return done


def mode_changing(chat_id: int) -> bool:
    """#1916: a change of the chat's permission mode has reached the bot and is
    neither saved nor refused yet. What it will be isn't known."""
    return chat_id in _MODE_CHANGES.values()


async def mode_settled(chat_id: int, only: Collection[object] | None = None) -> bool:
    """#1915: wait for those changes (``only``: for these of them). False when one
    still isn't through after ``WAIT_S``. A settings command never waits for a run,
    so a run may wait here."""

    def changes() -> list[anyio.Event]:
        return [
            done
            for done, chat in _MODE_CHANGES.items()
            if chat == chat_id and (only is None or done in only)
        ]

    if not changes():
        return True
    started = anyio.current_time()
    with anyio.move_on_after(WAIT_S):
        while waits := changes():
            await waits[0].wait()  # one more may have come meanwhile
    settled = not changes()
    logger.info(
        "run.mode_wait",
        chat_id=chat_id,
        waited_s=round(anyio.current_time() - started, 2),
        settled=settled,
    )
    return settled


def announce(
    chat_id: int, message_id: int, command: str | None = None, args: str = ""
) -> Callable[[], None]:
    """Register a settings command that can't be started yet (it waits behind a
    voice note, #1869). Call the result once the message has been routed: one
    that wasn't started after all holds nothing."""
    done = _register(chat_id, message_id, command, args)
    _ANNOUNCED.add(done)

    def routed() -> None:
        if done in _ANNOUNCED:
            _ANNOUNCED.discard(done)
            _landed(done)

    return routed


def start_soon(
    task_group: _TaskGroup,
    chat_id: int,
    message_id: int,
    func: Callable[..., Awaitable[Any]],
    *args: Any,
    wait: bool = False,
    command: str | None = None,
    command_args: str = "",
) -> None:
    """Start a settings command, registered before this returns.

    With *wait* (typed commands) it first waits for the chat's settings
    commands sent before it; never on itself or later ones (lower ids only).
    """
    done = _IN_FLIGHT.get(chat_id, {}).get(message_id)
    if done is not None and done in _ANNOUNCED:
        _ANNOUNCED.discard(done)
    else:
        done = _register(chat_id, message_id, command, command_args)

    async def _run() -> None:
        arrival_mode.SOURCE.set(done)  # whose writes these are (#1869)
        try:
            if wait:
                await wait_before(chat_id, message_id, waiter="command")
            await func(*args)
        finally:
            _landed(done)

    task_group.start_soon(_run)


class Guarded:
    """A task group whose ``start_soon`` goes through :func:`start_soon`."""

    __slots__ = (
        "_args",
        "_chat_id",
        "_command",
        "_message_id",
        "_task_group",
        "_wait",
    )

    def __init__(
        self,
        task_group: _TaskGroup,
        chat_id: int,
        message_id: int,
        *,
        wait: bool = False,
        command: str | None = None,
        args: str = "",
    ) -> None:
        self._args = args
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
            command_args=self._args,
        )


def commands_before(
    chat_id: int, message_id: int, *, listen: bool = False
) -> list[anyio.Event]:
    """The settings commands sent before *message_id* that haven't landed
    (``listen``: only those that set the listen mode)."""
    # Not ``_IN_FLIGHT``: two taps on one /config menu share its message id.
    return [
        done
        for done, (chat, mid, command) in _COMMANDS.items()
        if chat == chat_id
        and mid < message_id
        and (not listen or command in LISTEN_COMMANDS)
    ]


def pending_before(chat_id: int, message_id: int, *, listen: bool = False) -> bool:
    return bool(commands_before(chat_id, message_id, listen=listen))


async def wait_before(
    chat_id: int, message_id: int, *, waiter: str = "prompt", listen: bool = False
) -> bool:
    """Wait for the chat's settings commands sent before *message_id*. False
    when one that decides how a prompt runs hadn't landed after ``WAIT_S``."""
    pending = commands_before(chat_id, message_id, listen=listen)
    if not pending:
        return True
    started = anyio.current_time()
    with anyio.move_on_after(WAIT_S) as scope:
        for done in pending:
            await done.wait()
    missing = [
        command
        for done in pending
        if not done.is_set()
        and (command := _COMMANDS[done][2] or "unknown") in _RUN_SETTINGS | {"unknown"}
    ]
    logger.info(
        f"{waiter}.settings_wait",
        chat_id=chat_id,
        commands=len(pending),
        waited_s=round(anyio.current_time() - started, 2),
        timed_out=scope.cancelled_caught,
        **({"missing": missing} if missing else {}),
    )
    return not missing
