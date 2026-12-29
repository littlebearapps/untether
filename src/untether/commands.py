from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, overload, runtime_checkable

from .config import ConfigError
from .context import RunContext
from .ids import RESERVED_COMMAND_IDS
from .model import EngineId
from .plugins import COMMAND_GROUP, list_ids, load_plugin_backend
from .transport import MessageRef, RenderedMessage
from .transport_runtime import TransportRuntime

if TYPE_CHECKING:
    from .triggers.manager import TriggerManager

RunMode = Literal["emit", "capture"]


@dataclass(frozen=True, slots=True)
class RunRequest:
    prompt: str
    engine: EngineId | None = None
    context: RunContext | None = None


@dataclass(frozen=True, slots=True)
class RunResult:
    engine: EngineId
    message: RenderedMessage | None
    # Why the run didn't start, or None when it ran. ``"daily_budget"``: the
    # daily cost budget's "Stop at limit" refused it (#896); ``message`` then
    # holds the refusal text.
    refused: str | None = None


class CommandExecutor(Protocol):
    async def send(
        self,
        message: RenderedMessage | str,
        *,
        reply_to: MessageRef | None = None,
        notify: bool = True,
    ) -> MessageRef | None: ...

    async def edit(
        self,
        ref: MessageRef,
        message: RenderedMessage | str,
    ) -> MessageRef | None: ...

    async def run_one(
        self, request: RunRequest, *, mode: RunMode = "emit"
    ) -> RunResult: ...

    async def run_many(
        self,
        requests: Sequence[RunRequest],
        *,
        mode: RunMode = "emit",
        parallel: bool = False,
    ) -> list[RunResult]: ...


@dataclass(frozen=True, slots=True)
class CommandContext:
    command: str
    text: str
    args_text: str
    args: tuple[str, ...]
    message: MessageRef
    reply_to: MessageRef | None
    reply_text: str | None
    config_path: Path | None
    plugin_config: dict[str, Any]
    runtime: TransportRuntime
    executor: CommandExecutor
    # rc4 (#271): exposed to commands so /ping can render per-chat trigger
    # indicators. Transports without triggers pass None.
    trigger_manager: TriggerManager | None = None
    # rc4 (#271): the default chat_id that unscoped triggers fall back to
    # (Telegram transport: cfg.chat_id).
    default_chat_id: int | None = None
    # rc15 (#389): the live ``[transports.telegram.files] deny_globs`` so
    # /browse applies the same policy as /file. ``None`` = defaults.
    file_deny_globs: tuple[str, ...] | None = None
    # rc15 (#685): the callback query id of a button tap, so a backend whose
    # early toast reserved a claim can recognise its own claim in ``handle``.
    # ``None`` for text commands and callbacks without an id.
    callback_query_id: str | None = None
    # #950: what a plain prompt in this chat/topic would run with — the
    # topic or chat ``/agent`` default engine (``None`` = fall through to the
    # project → global defaults) and the ambient run context (topic/chat
    # ``/ctx`` binding or the chat's project; ``None`` = not known, use
    # ``runtime.default_context_for_chat``).
    default_engine_override: EngineId | None = None
    ambient_context: RunContext | None = None
    # #1818: when a button tap arrived (monotonic); ``None`` for text commands.
    received_at: float | None = None
    # #1935: the message a tapped button is on, as Telegram has it.
    card: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class CommandAttachment:
    """#418: a file a command replies with (Telegram: sent as a document).

    ``CommandResult.text`` becomes the caption. ``fallback_text`` is sent as a
    plain message instead when the upload fails or the file is too large.
    """

    filename: str
    content: bytes
    fallback_text: str | None = None


@dataclass(frozen=True, slots=True)
class CommandResult:
    text: str
    notify: bool = True
    reply_to: MessageRef | None = None
    parse_mode: str | None = None
    skip_reply: bool = False
    # #418: optional file attachment (text commands only; callbacks ignore it).
    attachment: CommandAttachment | None = None


@runtime_checkable
class CommandBackend(Protocol):
    """A slash-command / button-callback plugin.

    Optional attributes, read with ``getattr`` (so older plugins keep
    working):

    - ``callback_only: bool`` — the backend only answers inline-button taps
      (its callback data is ``<id>:…``). It is left out of the bot's command
      menu, and a typed ``/<id>`` gets a short harmless reply without
      reaching ``handle`` (#1068).
    - ``answer_early: bool`` + ``early_answer_toast(...)`` — answer the
      button tap before ``handle`` runs (#247).
    - ``defers_answer(args_text) -> bool`` + ``pop_late_toast(owner)`` — for
      those taps, answer after ``handle`` with the toast it left for the
      callback query id instead (#1281).
    """

    id: str
    description: str

    async def handle(self, ctx: CommandContext) -> CommandResult | None: ...


def is_callback_only(backend: object) -> bool:
    """#1068: True for a backend that only answers button taps."""
    return getattr(backend, "callback_only", False) is True


def _validate_command_backend(backend: object, ep) -> None:
    if not isinstance(backend, CommandBackend):
        raise TypeError(f"{ep.value} is not a CommandBackend")
    if backend.id != ep.name:
        raise ValueError(
            f"{ep.value} command id {backend.id!r} does not match entrypoint {ep.name!r}"
        )


@overload
def get_command(
    command_id: str,
    *,
    allowlist: Iterable[str] | None = None,
    required: Literal[True] = True,
) -> CommandBackend: ...


@overload
def get_command(
    command_id: str,
    *,
    allowlist: Iterable[str] | None = None,
    required: Literal[False],
) -> CommandBackend | None: ...


def get_command(
    command_id: str,
    *,
    allowlist: Iterable[str] | None = None,
    required: bool = True,
) -> CommandBackend | None:
    if command_id.lower() in RESERVED_COMMAND_IDS:
        raise ConfigError(f"Command id {command_id!r} is reserved.")
    return load_plugin_backend(
        COMMAND_GROUP,
        command_id,
        allowlist=allowlist,
        validator=_validate_command_backend,
        kind_label="command",
        required=required,
    )


def list_command_ids(*, allowlist: Iterable[str] | None = None) -> list[str]:
    return list_ids(
        COMMAND_GROUP,
        allowlist=allowlist,
        reserved_ids=RESERVED_COMMAND_IDS,
    )
