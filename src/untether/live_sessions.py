"""Engine-neutral live-session seam (#977).

A *live session* is an engine process kept running after its reply so later
turns (follow-ups, background wake-ups, steers) go into the same process
instead of a fresh ``--resume`` (#776). The bridge, the scheduler hook and the
Telegram loop ask this module for the engine's :class:`LiveSessionBackend`
rather than testing ``engine == "claude"`` and importing the Claude runner's
registry functions themselves.

Claude, Codex app-server (#964) and Antigravity (#977) are the backends. Claude's adapter
resolves every function on ``untether.runners.claude`` **at call time** and
forwards the caller's
arguments untouched, so behaviour, call shapes and monkeypatches are exactly
what the direct imports gave. This module imports no runner at import time
(``runners/claude.py`` imports ``runner.py``, which imports this).

Log event names stay with the caller: sites build them from
:attr:`LiveSessionBackend.log_ns` (``f"{b.log_ns}.live_session.…"``) and log
through their own module logger.
"""

from __future__ import annotations

import importlib
import time
from collections import OrderedDict
from collections.abc import Callable, Collection
from pathlib import Path
from types import ModuleType
from typing import Any, Protocol

import anyio

from .context import RunContext
from .utils.paths import get_run_context

__all__ = [
    "LiveSessionBackend",
    "LiveSessionView",
    "idle_live_session_counts",
    "live_backend",
    "note_thread_scoped_chat",
    "record_session_owner",
    "session_owned_elsewhere",
    "steer_backend",
    "supports_live_session",
    "wait_closing_exited",
]


class LiveSessionView(Protocol):
    """What callers may read off a live session without knowing the engine."""

    closing: bool


class LiveSessionBackend(Protocol):
    """One engine's live-session registry, as the engine-neutral code sees it."""

    engine: str
    """Engine id — the key of :func:`live_backend`."""
    display_name: str
    """Name used in user-visible text (``"Claude"``)."""
    log_ns: str
    """Prefix of the engine's ``<ns>.live_session.*`` log events."""
    supports_steer: bool
    """Whether a message can be written into a running turn (#775)."""

    def enabled(self) -> bool:
        """Engine-level kill switch, read on every call."""
        ...

    def get(self, session_id: str) -> LiveSessionView | None: ...

    def is_accepting(self, session_id: str) -> bool:
        """A live process owns ``session_id`` and a follow-up can be written."""
        ...

    def idle_count(self) -> int:
        """Sessions idle between turns that still hold a process (#838)."""
        ...

    def linger_info(self, session_id: str) -> tuple[bool, int] | None:
        """``(post_result, live_bg_count)`` of the owning process, or None."""
        ...

    def turn_pending(self, session_id: str) -> bool:
        """A follow-up written now would wait behind a turn (#1154)."""
        ...

    def live_bg_count(self, session_id: str) -> int:
        """Live background handles held by the owning process (#647)."""
        ...

    async def interrupt_pending_turn(
        self, session_id: str, *, any_turn: bool = False
    ) -> bool:
        """End a turn waiting on an approval with the engine's native interrupt
        (#845); True once the turn ended, else the caller's stop path runs.
        ``any_turn``: interrupt even with nothing pending (#1125)."""
        ...

    def holds_background_jobs(self, session_id: str) -> bool:
        """Work outside the engine's own task map holds the session open
        (Claude: a Codex plugin job, #1186) — closing it stops that work (#1267)."""
        ...

    def spawn_options(self, session_id: str) -> Any:
        """The run options the live process was spawned with (None: no session)."""
        ...

    def spawn_cwd(self, session_id: str) -> Path | None:
        """The directory the live process was spawned in (#996)."""
        ...

    def pre_inject_close_reason(self, session_id: str) -> str | None:
        """A reason the session must be closed instead of taking a follow-up."""
        ...

    async def close_idle_for_continue(self, cwd: Path | None) -> int:
        """Close clean-idle sessions spawned in ``cwd`` for a ``/continue``
        there (#1275); returns how many were closed."""
        ...

    def closing_cwds(self) -> Collection[Path | None]:
        """Where processes told to close haven't exited yet (#1733): a
        ``/continue`` there would meet one still holding its session."""
        ...

    def followup_unstarted(self, session_id: str) -> bool:
        """A follow-up is written but its turn hasn't started (#1732): the
        engine may still run it after its stdin closes."""
        ...

    def followup_next(self, session_id: str, command_uuid: str) -> bool:
        """#1867: the engine has been given this very follow-up, hasn't given
        up on it, and no turn of the session is open but its own (the engine
        can be ahead of the bridge): a cancel now stops it and nothing else.
        False when that isn't certain."""
        ...

    async def inject_when_idle(
        self, session_id: str, text: str, *, command_uuid: str, **kwargs: Any
    ) -> bool:
        """``cancel=`` (optional): the scheduler's #935 token."""
        ...

    async def close(
        self,
        session_id: str,
        reason: str,
        *,
        notice: bool = False,
        only_if_idle: bool = False,
    ) -> bool: ...

    def add_listener(
        self, session_id: str, callback: Callable[[str, dict[str, Any]], Any]
    ) -> bool: ...

    async def close_steer_window(self, session_id: str, reason: str) -> bool: ...

    async def steer(self, session_id: str, text: str, **kwargs: Any) -> Any:
        """Write ``text`` into the session now; returns the engine's outcome."""
        ...

    async def wait_for_handoff(self, session_id: str, timeout_s: float) -> Any:
        """Wait for the process owning ``session_id`` to exit (#633)."""
        ...


class _ClaudeLive:
    """Claude's backend: a thin, lazy view of ``untether.runners.claude``."""

    engine = "claude"
    display_name = "Claude"
    log_ns = "claude"
    supports_steer = True
    # live_followup passes a ``recheck`` for the write (#1433).
    rechecks_before_write = True

    @staticmethod
    def _claude() -> ModuleType:
        # Looked up per call, never cached: tests replace the module's
        # functions and registries, and the module imports ``runner.py``.
        return importlib.import_module("untether.runners.claude")

    def enabled(self) -> bool:
        # `[watchdog] live_sessions` is read per spawn in the runner; a
        # session that was not kept live is simply absent from the registry.
        return True

    def get(self, session_id: str) -> Any:
        return self._claude().get_live_session(session_id)

    def is_accepting(self, session_id: str) -> bool:
        return self._claude().is_session_accepting(session_id)

    def idle_count(self) -> int:
        return self._claude().idle_live_session_count()

    def linger_info(self, session_id: str) -> tuple[bool, int] | None:
        return self._claude().session_linger_info(session_id)

    def turn_pending(self, session_id: str) -> bool:
        return self._claude().session_turn_pending(session_id)

    def live_bg_count(self, session_id: str) -> int:
        return self._claude().session_live_bg_count(session_id)

    async def interrupt_pending_turn(
        self, session_id: str, *, any_turn: bool = False
    ) -> bool:
        return await self._claude().interrupt_pending_turn(
            session_id, any_turn=any_turn
        )

    def holds_background_jobs(self, session_id: str) -> bool:
        return self._claude().session_holds_plugin_jobs(session_id)

    def spawn_options(self, session_id: str) -> Any:
        live = self.get(session_id)
        return None if live is None else live.state.spawn_run_options

    def spawn_cwd(self, session_id: str) -> Path | None:
        live = self.get(session_id)
        return None if live is None else live.state.spawn_cwd

    def pre_inject_close_reason(self, session_id: str) -> str | None:
        # #383: the CLI refused to go back into plan mode.
        live = self.get(session_id)
        if live is not None and live.state.plan_rearm_failed:
            return "plan_rearm_failed"
        return None

    async def close_idle_for_continue(self, cwd: Path | None) -> int:
        return await self._claude().close_idle_live_sessions_for_continue(cwd)

    def closing_cwds(self) -> Collection[Path | None]:
        return ()  # waits at spawn: ``_release_live_sessions_for_continue``

    def followup_unstarted(self, session_id: str) -> bool:
        live = self.get(session_id)
        return live is not None and bool(live.state.awaiting_injected)

    def followup_next(self, session_id: str, command_uuid: str) -> bool:
        live = self.get(session_id)
        if live is not None and live.state.turn_open:
            return live.state.turn_command_uuid == command_uuid
        return (
            live is not None
            and live.idle
            and self._claude()._awaiting_injected(live.state)
            and command_uuid in live.state.awaiting_injected
        )

    async def inject_when_idle(
        self, session_id: str, text: str, *, command_uuid: str, **kwargs: Any
    ) -> bool:
        return await self._claude().inject_when_idle(
            session_id, text, command_uuid=command_uuid, **kwargs
        )

    async def close(self, session_id: str, reason: str, **kwargs: Any) -> bool:
        # ``notice`` / ``only_if_idle`` pass through exactly as given.
        return await self._claude().close_live_session(session_id, reason, **kwargs)

    def add_listener(
        self, session_id: str, callback: Callable[[str, dict[str, Any]], Any]
    ) -> bool:
        return self._claude().add_live_session_listener(session_id, callback)

    async def close_steer_window(self, session_id: str, reason: str) -> bool:
        return await self._claude().close_steer_window(session_id, reason)

    async def steer(self, session_id: str, text: str, **kwargs: Any) -> Any:
        return await self._claude().steer_into_session(session_id, text, **kwargs)

    async def wait_for_handoff(self, session_id: str, timeout_s: float) -> Any:
        return await self._claude().wait_for_session_handoff(session_id, timeout_s)


class _CodexLive:
    """Codex app-server's backend (#964): the run states in
    ``untether.runners.codex_app_server._RUNS_BY_THREAD``, resolved at call
    time like ``_ClaudeLive``. A run kept live (``live_mode``) takes
    follow-ups; a per-run one is only a steer target (964-2). On the exec
    transport there is never an entry, and steer reports "not supported"."""

    engine = "codex"
    display_name = "Codex"
    log_ns = "codex"
    # live_followup passes a ``recheck`` for the write (#1433).
    rechecks_before_write = True

    @staticmethod
    def _cas() -> ModuleType:
        return importlib.import_module("untether.runners.codex_app_server")

    @property
    def supports_steer(self) -> bool:
        return bool(self._cas().APP_SERVER_ACTIVE)

    def enabled(self) -> bool:
        # `[watchdog] live_sessions` is read per spawn (as Claude's): a run
        # not kept live is never accepting. #1431: a session kept live before
        # a hot reload to exec still owns its thread, so it stays reachable
        # (to be closed: ``pre_inject_close_reason``).
        cas = self._cas()
        return bool(cas.APP_SERVER_ACTIVE) or any(
            s.live_mode and not s.closing for s in cas._RUNS_BY_THREAD.values()
        )

    def _live(self, session_id: str) -> Any:
        return self._cas()._live(session_id)

    def get(self, session_id: str) -> Any:
        live = self._live(session_id)
        return live if live is not None else self._cas().STEER_BACKEND.get(session_id)

    def is_accepting(self, session_id: str) -> bool:
        live = self._live(session_id)
        return bool(self._cas()._accepting(live)) and not live.steer_closed

    def idle_count(self) -> int:
        cas = self._cas()
        return sum(
            1
            for s in cas._RUNS_BY_THREAD.values()
            if s.live_mode and not s.closing and cas._is_idle(s)
        )

    def linger_info(self, session_id: str) -> tuple[bool, int] | None:
        live = self._live(session_id)
        return None if live is None else (bool(self._cas()._is_idle(live)), 0)

    def turn_pending(self, session_id: str) -> bool:
        live = self._live(session_id)
        return live is not None and not self._cas()._is_idle(live)

    def live_bg_count(self, session_id: str) -> int:
        return 0  # no stable background-terminal list (D3, #967)

    async def interrupt_pending_turn(
        self, session_id: str, *, any_turn: bool = False
    ) -> bool:
        return await self._cas().interrupt_pending_turn(session_id, any_turn=any_turn)

    def holds_background_jobs(self, session_id: str) -> bool:
        return False

    def spawn_options(self, session_id: str) -> Any:
        live = self._live(session_id)
        return None if live is None else live.spawn_options

    def spawn_cwd(self, session_id: str) -> Path | None:
        live = self._live(session_id)
        return None if live is None else live.spawn_cwd

    def pre_inject_close_reason(self, session_id: str) -> str | None:
        # #1431: the transport changed to exec since spawn: close the idle
        # session now, so the message resumes through exec at once instead of
        # waiting out the idle grace.
        cas = self._cas()
        if not cas.APP_SERVER_ACTIVE:
            return "options_changed"
        # #965 D1: a stable process can't take its thread out of Plan mode;
        # #1450: or it was spawned with other extra_args. The message resumes
        # on a fresh one.
        live = self._live(session_id)
        if live is not None and cas._respawn_needed(live):
            return "options_changed"
        return None

    async def close_idle_for_continue(self, cwd: Path | None) -> int:
        return await self._cas().close_idle_for_continue(cwd)

    def closing_cwds(self) -> Collection[Path | None]:
        # A per-run process being torn down holds its thread too, and so does
        # one a /cancel is still interrupting (steers are refused first).
        runs = self._cas()._RUNS_BY_THREAD.values()
        return {s.spawn_cwd for s in runs if s.closing or s.steer_closed}

    def followup_unstarted(self, session_id: str) -> bool:
        live = self._live(session_id)
        return live is not None and live.pending_start is not None

    def followup_next(self, session_id: str, command_uuid: str) -> bool:
        live = self._live(session_id)
        if live is not None and live.turn_open:
            return live.turn_command_uuid == command_uuid
        return (
            live is not None
            and self._cas()._expire_stale_start(live)
            and (wait := live.pending_start) is not None
            and wait.sent
            and wait.command_uuid == command_uuid
        )

    async def inject_when_idle(
        self, session_id: str, text: str, *, command_uuid: str, **kwargs: Any
    ) -> bool:
        return await self._cas().inject_when_idle(
            session_id, text, command_uuid=command_uuid, **kwargs
        )

    async def close(self, session_id: str, reason: str, **kwargs: Any) -> bool:
        return await self._cas().close_live_session(session_id, reason, **kwargs)

    def add_listener(
        self, session_id: str, callback: Callable[[str, dict[str, Any]], Any]
    ) -> bool:
        state = self._cas()._RUNS_BY_THREAD.get(session_id)
        if state is None:
            return False
        state.listeners.append(callback)
        return True

    async def close_steer_window(self, session_id: str, reason: str) -> bool:
        return await self._cas().close_steer_window(session_id, reason)

    async def steer(self, session_id: str, text: str, **kwargs: Any) -> Any:
        return await self._cas().steer_into_session(session_id, text, **kwargs)

    async def wait_for_handoff(self, session_id: str, timeout_s: float) -> Any:
        return await self._cas().wait_for_handoff(session_id, timeout_s)


class _AgyLive:
    """Antigravity's backend (#977): warm ``agy`` processes in
    ``untether.antigravity.live`` (resolved at call time). A one-shot run
    has no entry and stays a steer target through its gate, as before
    (#981); a warm one takes follow-ups between turns. agy has no
    turn-only interrupt (P7) and holds its result for background work, so
    there is no background count and nothing to interrupt natively."""

    engine = "antigravity"
    display_name = "Antigravity"
    log_ns = "antigravity"
    # live_followup passes a chat-options ``recheck`` for the write (review H1).
    rechecks_before_write = True

    @staticmethod
    def _live() -> ModuleType:
        return importlib.import_module("untether.antigravity.live")

    @staticmethod
    def _gate() -> Any:
        return importlib.import_module("untether.antigravity.gate_server").STEER_BACKEND

    @property
    def supports_steer(self) -> bool:
        return bool(self._gate().supports_steer)

    def enabled(self) -> bool:
        # ``[antigravity] live_sessions``, read per call. A process already
        # warm when the switch goes off stays routed here: refusing its
        # follow-ups would leave each one waiting out the #633 handoff behind
        # a process that holds the conversation. ``inject_when_idle`` closes
        # it at the next follow-up instead (#1479), once idle.
        live = self._live()
        return bool(live._ENTRIES) or bool(live.switch_on())

    def get(self, session_id: str) -> Any:
        entry = self._live().entry(session_id)
        return entry if entry is not None else self._gate().get(session_id)

    def is_accepting(self, session_id: str) -> bool:
        live = self._live()
        return bool(live.accepting(live.entry(session_id)))

    def idle_count(self) -> int:
        return int(self._live().idle_count())

    def linger_info(self, session_id: str) -> tuple[bool, int] | None:
        entry = self._live().entry(session_id)
        return None if entry is None else (entry.state.warm_turns > 0, 0)

    def turn_pending(self, session_id: str) -> bool:
        live = self._live()
        entry = live.entry(session_id)
        return entry is not None and not live.is_idle(entry.state)

    def live_bg_count(self, session_id: str) -> int:
        return 0  # agy holds its result while background work runs

    async def interrupt_pending_turn(
        self, session_id: str, *, any_turn: bool = False
    ) -> bool:
        return False  # P7: SIGINT ends the process; the stop path runs

    def holds_background_jobs(self, session_id: str) -> bool:
        return False

    def spawn_options(self, session_id: str) -> Any:
        entry = self._live().entry(session_id)
        return None if entry is None else entry.spawn_options

    def spawn_cwd(self, session_id: str) -> Path | None:
        entry = self._live().entry(session_id)
        return None if entry is None else entry.spawn_cwd

    def pre_inject_close_reason(self, session_id: str) -> str | None:
        # A gate that died (or closed) mid-session can't carry questions or
        # steer into the next turn: resume through a fresh, gated spawn.
        entry = self._live().entry(session_id)
        gate = None if entry is None else entry.state.gate
        if gate is not None and (gate.dead or gate.closed):
            return "gate_not_ready"
        return None

    async def close_idle_for_continue(self, cwd: Path | None) -> int:
        return await self._live().close_idle_for_continue(cwd)

    def closing_cwds(self) -> Collection[Path | None]:
        entries = self._live()._ENTRIES
        return {e.spawn_cwd for e in entries if e.closing or e.cancelling}

    def followup_unstarted(self, session_id: str) -> bool:
        live = self._live()
        entry = live.entry(session_id)
        return entry is not None and live.line_pending(entry.state)

    def followup_next(self, session_id: str, command_uuid: str) -> bool:
        live = self._live()
        entry = live.entry(session_id)
        if entry is not None and entry.state.warm_turn_open:
            return entry.state.warm_turn_uuid == command_uuid
        return (
            entry is not None
            and live.line_pending(entry.state)
            and command_uuid in [*entry.state.warm_uuids][entry.state.warm_expired :]
        )

    async def inject_when_idle(
        self, session_id: str, text: str, *, command_uuid: str, **kwargs: Any
    ) -> bool:
        return await self._live().inject_when_idle(
            session_id, text, command_uuid=command_uuid, **kwargs
        )

    async def close(self, session_id: str, reason: str, **kwargs: Any) -> bool:
        return await self._live().close(session_id, reason, **kwargs)

    def add_listener(
        self, session_id: str, callback: Callable[[str, dict[str, Any]], Any]
    ) -> bool:
        entry = self._live().entry(session_id)
        if entry is None:
            return False
        entry.listeners.append(callback)
        return True

    async def close_steer_window(self, session_id: str, reason: str) -> bool:
        return await self._live().close_steer_window(session_id, reason)

    async def steer(self, session_id: str, text: str, **kwargs: Any) -> Any:
        live = self._live()
        entry = live.entry(session_id)
        if entry is not None and live.is_idle(entry.state):
            # Between turns there is nothing to steer: "no running turn",
            # and the queue path writes it as the next turn.
            return None
        return await self._gate().steer(session_id, text, **kwargs)

    async def wait_for_handoff(self, session_id: str, timeout_s: float) -> Any:
        return await self._live().wait_for_handoff(session_id, timeout_s)


# Static on purpose: no entry points until a fourth engine needs one.
_BACKENDS: dict[str, LiveSessionBackend] = {
    "claude": _ClaudeLive(),
    "codex": _CodexLive(),  # #964
    "antigravity": _AgyLive(),  # #977
}


def live_backend(engine: str | None) -> LiveSessionBackend | None:
    """The live-session backend for ``engine``, or None when it has none."""
    if not engine:
        return None
    return _BACKENDS.get(engine)


# #981: engines that can take a mid-turn message without a live process.
# Antigravity's steer went through its gate hook (``PreInvocation
# .injectSteps``) this way until #977 registered its live backend, which
# delegates steer to the same gate; ``steer_backend`` checks the live
# backend first, so this entry is now only the fallback shape. Resolved
# lazily: the module imports the registry.
_STEER_ONLY: dict[str, tuple[str, str]] = {
    "antigravity": ("untether.antigravity.gate_server", "STEER_BACKEND"),
}


# #1591: the chat and thread whose run last reported each session, so a
# steer or queued follow-up that names a session id from another chat (or
# another forum topic) never reaches its process. shortcut: bounded, an
# evicted or never-run session reads as unowned; a live session outlives
# 4096 newer ones only in theory.
_SESSION_OWNER_CAP = 4096
# The third item is the run's project and branch, for a reply where the 🏷 line
# is hidden (#243).
_SESSION_OWNER: OrderedDict[
    tuple[str, str], tuple[int, int | None, RunContext | None]
] = OrderedDict()
# Chats whose thread id is a topic (forum supergroups, private chats), as
# ``telegram.topics.thread_filter_for`` decides. Elsewhere it is a reply-chain
# root and ownership is per chat.
_THREAD_SCOPED_CHATS: set[int] = set()


def note_thread_scoped_chat(chat_id: int) -> None:
    _THREAD_SCOPED_CHATS.add(chat_id)


def record_session_owner(
    engine: str, session_id: str, chat_id: int, thread_id: int | None = None
) -> None:
    """A run in ``chat_id`` / ``thread_id`` reported ``session_id``."""
    key = (engine, session_id)
    _SESSION_OWNER[key] = (chat_id, thread_id, get_run_context())
    _SESSION_OWNER.move_to_end(key)
    while len(_SESSION_OWNER) > _SESSION_OWNER_CAP:
        _SESSION_OWNER.popitem(last=False)


def _topic(thread_id: int | None) -> int:
    return 1 if thread_id is None else thread_id  # General is topic 1


def topic_filter(
    chat_id: int, thread_id: int | None
) -> Callable[[int | None], bool] | None:
    """Matches ``thread_id``'s topic; None = the whole chat (no topics)."""
    if chat_id not in _THREAD_SCOPED_CHATS:
        return None
    return lambda other: _topic(other) == _topic(thread_id)


def session_owned_elsewhere(
    engine: str, session_id: str, chat_id: int, thread_id: int | None
) -> bool:
    """True when another chat (or forum topic) last ran ``session_id``.
    Unknown owners read False (the session never ran through the bridge)."""
    owner = _SESSION_OWNER.get((engine, session_id))
    if owner is None:
        return False
    owner_chat, owner_thread, _ = owner
    if owner_chat != chat_id:
        return True
    return chat_id in _THREAD_SCOPED_CHATS and _topic(owner_thread) != _topic(thread_id)


def session_run_context(
    engine: str, session_id: str, chat_id: int | None = None
) -> RunContext | None:
    """#243: where ``session_id`` last ran, if that was in ``chat_id`` (None:
    any chat). None after a restart, or once evicted."""
    owner = _SESSION_OWNER.get((engine, session_id))
    if owner is None or (chat_id is not None and owner[0] != chat_id):
        return None
    return owner[2]


def steer_backend(engine: str | None) -> Any:
    """What ``/steer`` writes into for ``engine``: its live-session backend,
    else a steer-only target, else None. Needs ``engine``, ``display_name``,
    ``supports_steer``, ``get(session_id)`` (``.closing``) and
    ``steer(session_id, text, **kwargs)``."""
    live = live_backend(engine)
    if live is not None or not engine:
        return live
    target = _STEER_ONLY.get(engine)
    if target is None:
        return None
    module, name = target
    return getattr(importlib.import_module(module), name)


CLOSING_POLL_S = 0.1


async def wait_closing_exited(
    backend: LiveSessionBackend,
    cwd: Path | None,
    timeout_s: float,
    *,
    cancel: Any = None,
) -> bool:
    """#1733: wait until no closing process spawned in ``cwd`` is left, for a
    ``/continue`` there. False once ``timeout_s`` has passed or ``cancel``
    (the scheduler's #935 token) is cancelled."""
    deadline = time.monotonic() + timeout_s
    while cwd in backend.closing_cwds():
        if time.monotonic() >= deadline or (cancel is not None and cancel.cancelled):
            return False
        await anyio.sleep(CLOSING_POLL_S)
    return True


def supports_live_session(engine: str | None) -> bool:
    """True when ``engine`` has a backend and its kill switch is on."""
    backend = live_backend(engine)
    return backend is not None and backend.enabled()


def idle_live_session_counts() -> dict[str, int]:
    """Idle live sessions per engine, for the pre-spawn guard (#838).

    A failing backend counts as zero — diagnostics must never block a spawn.
    """
    counts: dict[str, int] = {}
    for engine, backend in _BACKENDS.items():
        try:
            counts[engine] = backend.idle_count()
        except Exception:  # noqa: BLE001
            counts[engine] = 0
    return counts
