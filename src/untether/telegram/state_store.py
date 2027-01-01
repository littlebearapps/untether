from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol

import anyio
import msgspec

from ..context import RunContext
from ..utils.json_state import atomic_write_json

# Engines whose session belongs to the folder it started in: Pi refuses it
# anywhere else, OpenCode hangs, and agy goes on working in the old folder
# (#1864). A chat keeps one per project and branch; every other engine can take
# its session along to another project.
_FOLDER_BOUND_ENGINES = frozenset({"antigravity", "opencode", "pi"})
# ``session_kept_elsewhere`` for an agy entry from before the slots.
BEFORE_SLOTS = RunContext()


def session_slot(engine: str, context: RunContext | None) -> str:
    """The key of a chat's (or topic's) saved session: the engine, plus
    ``@project[@branch]`` for one that can't leave its folder."""
    if engine not in _FOLDER_BOUND_ENGINES:
        return engine
    project = (context.project if context is not None else None) or ""
    branch = f"@{context.branch}" if context is not None and context.branch else ""
    return f"{engine}@{project}{branch}"


def saved_session(
    sessions: dict[str, Any], engine: str, context: RunContext | None
) -> str | None:
    """Also makes it the newest: a message that goes into a warm process saves
    nothing, and ``session_kept_elsewhere`` names the project used last."""
    # A bare engine key of a folder-bound engine is from before the slots: its
    # folder isn't known, and the next save replaces it. agy would silently work
    # in that folder, so its entry isn't used at all (#1864).
    slot = session_slot(engine, context)
    for key in (slot,) if engine == "antigravity" else (slot, engine):
        if key in sessions and sessions[key].resume:
            sessions[key] = sessions.pop(key)
            return sessions[key].resume
    return None


def save_session(
    sessions: dict[str, Any], engine: str, context: RunContext | None, state: Any
) -> None:
    sessions.pop(engine, None)
    slot = session_slot(engine, context)
    sessions.pop(slot, None)  # newest last
    sessions[slot] = state


def slots_naming(
    sessions: Mapping[str, Any], engine: str, context: RunContext | None, resume: str
) -> list[str]:
    """The slots a failed resume in ``context`` may clear. The same session in
    another project's slot is healthy: it just can't run here (#1843)."""
    here = {session_slot(engine, context), engine}
    return [k for k in sessions if k in here and sessions[k].resume == resume]


def engine_slots(sessions: Mapping[str, Any], engine: str) -> list[str]:
    return [key for key in sessions if key.split("@", 1)[0] == engine]


def session_kept_elsewhere(
    sessions: Mapping[str, Any], engine: str, context: RunContext | None
) -> RunContext | None:
    """Where the engine's newest saved session of another project (or branch)
    is; None without one."""
    if engine == "antigravity" and engine in sessions:
        return BEFORE_SLOTS
    here = session_slot(engine, context)
    others = [
        key for key in engine_slots(sessions, engine) if key not in (here, engine)
    ]
    if not others:
        return None
    _, _, place = others[-1].partition("@")
    project, _, branch = place.partition("@")
    return RunContext(project=project or None, branch=branch or None)


class _Logger(Protocol):
    def warning(self, event: str, **fields: Any) -> None: ...


class _VersionedState(Protocol):
    version: int


class JsonStateStore[T: _VersionedState]:
    def __init__(
        self,
        path: Path,
        *,
        version: int,
        state_type: type[T],
        state_factory: Callable[[], T],
        log_prefix: str,
        logger: _Logger,
    ) -> None:
        self._path = path
        self._lock = anyio.Lock()
        self._loaded = False
        # Read at least once: what is in memory is the last good state (#1869).
        self.known = False
        self._mtime_ns: int | None = None
        self._state_type = state_type
        self._state_factory = state_factory
        self._version = version
        self._log_prefix = log_prefix
        self._logger = logger
        self._state = state_factory()
        # #1381: called with (path, backup) after a quarantine, so the
        # transport can tell the admins their saved settings were reset.
        self.on_quarantine: Callable[[Path, Path], None] | None = None

    @property
    def loaded(self) -> bool:
        """Whether the last read of the file worked (#1962). One that failed after
        an earlier one means that something else wrote to it since."""
        return self._loaded

    def _stat_mtime_ns(self) -> int | None:
        try:
            return self._path.stat().st_mtime_ns
        except FileNotFoundError:
            return None

    def _reload_locked_if_needed(self) -> None:
        current = self._stat_mtime_ns()
        if self._loaded and current == self._mtime_ns:
            return
        self._load_locked()
        self.known = self.known or self._loaded

    def _load_locked(self) -> None:
        mtime_ns = self._stat_mtime_ns()
        if mtime_ns is None:
            self._loaded = True
            self._mtime_ns = None
            self._state = self._state_factory()
            return
        try:
            raw = self._path.read_bytes()
        except OSError as exc:
            # #1277: a failed read (EIO, EMFILE, ...) says nothing about the
            # file. Keep the last good state, retry on the next access and
            # refuse saves until then, so the file is never overwritten.
            self._loaded = False
            self._log_load_failed(exc)
            return
        try:
            payload = msgspec.json.decode(raw, type=self._state_type)
        except Exception as exc:  # noqa: BLE001
            self._log_load_failed(exc)
            self._quarantine_locked()
            return
        if payload.version != self._version:
            self._logger.warning(
                f"{self._log_prefix}.version_mismatch",
                path=str(self._path),
                version=payload.version,
                expected=self._version,
            )
            self._quarantine_locked()
            return
        self._loaded = True
        self._mtime_ns = mtime_ns
        self._state = payload

    def _log_load_failed(self, exc: Exception) -> None:
        self._logger.warning(
            f"{self._log_prefix}.load_failed",
            path=str(self._path),
            error=str(exc),
            error_type=exc.__class__.__name__,
        )

    def _quarantine_locked(self) -> None:
        """#1277: move an undecodable (or other-version) file aside before
        starting fresh, so its bytes survive for a manual restore."""
        backup = self._path.with_name(f"{self._path.name}.corrupt-{time.time_ns()}")
        try:
            os.replace(self._path, backup)
        except OSError as exc:
            # Can't move it: stay unloaded (saves refused) rather than
            # overwrite the only copy.
            self._loaded = False
            self._log_load_failed(exc)
            return
        with contextlib.suppress(OSError):
            os.chmod(backup, 0o600)  # #1595: it still holds chat state
        self._logger.warning(
            f"{self._log_prefix}.quarantined", path=str(self._path), backup=str(backup)
        )
        self._loaded = True
        self._mtime_ns = None
        self._state = self._state_factory()
        if self.on_quarantine is not None:
            try:
                self.on_quarantine(self._path, backup)
            except Exception as exc:  # noqa: BLE001 — a notice must not break reads
                self._logger.warning(
                    f"{self._log_prefix}.quarantine_notice_failed", error=str(exc)
                )

    def _save_locked(self) -> None:
        if not self._loaded:
            # #1277: the last read failed, so in-memory state may be stale or
            # empty; writing it would wipe the file.
            self._logger.warning(
                f"{self._log_prefix}.save_skipped", path=str(self._path)
            )
            return
        payload = msgspec.to_builtins(self._state)
        atomic_write_json(self._path, payload)
        self._mtime_ns = self._stat_mtime_ns()
