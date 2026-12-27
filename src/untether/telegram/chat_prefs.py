from __future__ import annotations

from pathlib import Path

import msgspec

from ..arrival_mode import mode_changed
from ..context import RunContext
from ..logging import get_logger
from ..runners.run_options import CLAUDE_PLAN_AUTO_MODE
from ..transport import ChannelId
from ..utils.antigravity_plan import end_discussion
from .engine_overrides import (
    EngineOverrides,
    migrate_legacy_overrides,
    normalize_overrides,
)
from .followup_mode import FollowupMode, normalize_followup_mode
from .state_store import JsonStateStore

logger = get_logger(__name__)

STATE_VERSION = 1
STATE_FILENAME = "telegram_chat_prefs_state.json"


class _ChatPrefs(msgspec.Struct, forbid_unknown_fields=False):
    default_engine: str | None = None
    # #297: storage field name preserved for backward compat with existing
    # state files. User-facing name is "listen mode" — see listen_mode.py.
    trigger_mode: str | None = None
    context_project: str | None = None
    context_branch: str | None = None
    engine_overrides: dict[str, EngineOverrides] = msgspec.field(default_factory=dict)
    # #775: "queue" | "steer" — kept out of EngineOverrides on purpose.
    followup_mode: str | None = None


class _ChatPrefsState(msgspec.Struct, forbid_unknown_fields=False):
    version: int
    chats: dict[str, _ChatPrefs] = msgspec.field(default_factory=dict)
    # #741 one-shot marker: has the legacy Claude `auto` → `plan-auto` rewrite
    # run against this file?  Deliberately a field rather than a STATE_VERSION
    # bump — `JsonStateStore` *discards* state on a version mismatch, so
    # bumping would wipe every chat's prefs to migrate one value.  Absent in
    # pre-0.35.5rc8 files, which decode to False and get migrated.
    permission_mode_migrated: bool = False


def resolve_prefs_path(config_path: Path) -> Path:
    return config_path.with_name(STATE_FILENAME)


class ChatPrefsNotSaved(RuntimeError):
    """A settings change refused because the prefs file can't be read."""

    def __init__(self) -> None:
        super().__init__(
            "couldn't save this setting: the chat settings file can't be read"
            " right now, so nothing changed. Try again shortly."
        )


_SHARED_STORES: dict[Path, ChatPrefsStore] = {}


def shared_prefs_store(config_path: Path) -> ChatPrefsStore:
    """#1373: one store per prefs file for runs and settings commands alike,
    so while the file can't be read both see its last good state."""
    path = resolve_prefs_path(config_path)
    store = _SHARED_STORES.get(path)
    if store is None:
        store = _SHARED_STORES[path] = ChatPrefsStore(path)
    return store


def _chat_key(chat_id: ChannelId) -> str:
    return str(chat_id)


def _normalize_text(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


def _normalize_listen_mode(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip().lower()
    if value == "mentions":
        return "mentions"
    if value == "all":
        return None
    return None


# #297: legacy alias kept so external imports don't break in this release.
_normalize_trigger_mode = _normalize_listen_mode


def _normalize_engine_id(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip().lower()
    return value or None


def _new_state() -> _ChatPrefsState:
    return _ChatPrefsState(version=STATE_VERSION, chats={})


class ChatPrefsStore(JsonStateStore[_ChatPrefsState]):
    def __init__(self, path: Path) -> None:
        super().__init__(
            path,
            version=STATE_VERSION,
            state_type=_ChatPrefsState,
            state_factory=_new_state,
            log_prefix="telegram.chat_prefs",
            logger=logger,
        )

    def _reload_locked_if_needed(self) -> None:
        super()._reload_locked_if_needed()
        self._migrate_permission_modes_locked()

    def _reload_for_write_locked(self) -> None:
        """#1373: refuse a change while the file can't be read, before the
        in-memory state is touched (the save would be skipped, #1277)."""
        self._reload_locked_if_needed()
        if not self._loaded:
            raise ChatPrefsNotSaved

    def _migrate_permission_modes_locked(self) -> None:
        """One-shot rewrite of the legacy Claude ``auto`` spelling (#741).

        Runs against each state file exactly once, guarded by the persisted
        ``permission_mode_migrated`` flag.  It has to be one-shot rather than
        applied on every read: after the rename, ``auto`` is a value a user can
        legitimately *choose* from ``/planmode`` or ``/config`` to mean Claude
        Code's own auto mode, so a read-time rewrite would make the new mode
        permanently unreachable through the UI.
        """
        if self._state.permission_mode_migrated:
            return
        migrated_chats = 0
        for chat in self._state.chats.values():
            for engine_key, override in list(chat.engine_overrides.items()):
                updated = migrate_legacy_overrides(engine_key, override)
                if updated is not override:
                    chat.engine_overrides[engine_key] = updated
                    migrated_chats += 1
        self._state.permission_mode_migrated = True
        self._save_locked()
        if migrated_chats:
            logger.info(
                "chat_prefs.permission_mode.migrated",
                path=str(self._path),
                overrides=migrated_chats,
                legacy="auto",
                renamed_to=CLAUDE_PLAN_AUTO_MODE,
            )

    async def get_default_engine(self, chat_id: ChannelId) -> str | None:
        async with self._lock:
            self._reload_locked_if_needed()
            chat = self._get_chat_locked(chat_id)
            if chat is None:
                return None
            return _normalize_text(chat.default_engine)

    async def set_default_engine(self, chat_id: ChannelId, engine: str | None) -> None:
        end_discussion(chat_id)
        normalized = _normalize_text(engine)
        async with self._lock:
            self._reload_for_write_locked()
            chat = self._get_chat_locked(chat_id)
            if normalized is None:
                if chat is None:
                    return
                chat.default_engine = None
                if self._chat_is_empty(chat):
                    self._remove_chat_locked(chat_id)
                self._save_locked()
                logger.info("prefs.engine.cleared", chat_id=chat_id)
                return
            chat = self._ensure_chat_locked(chat_id)
            chat.default_engine = normalized
            self._save_locked()
            logger.info("prefs.engine.set", chat_id=chat_id, engine=normalized)

    async def clear_default_engine(self, chat_id: ChannelId) -> None:
        await self.set_default_engine(chat_id, None)

    async def get_listen_mode(self, chat_id: ChannelId) -> str | None:
        async with self._lock:
            self._reload_locked_if_needed()
            chat = self._get_chat_locked(chat_id)
            if chat is None:
                return None
            return _normalize_listen_mode(chat.trigger_mode)

    async def set_listen_mode(self, chat_id: ChannelId, mode: str | None) -> None:
        normalized = _normalize_listen_mode(mode)
        async with self._lock:
            self._reload_for_write_locked()
            chat = self._get_chat_locked(chat_id)
            if normalized is None:
                if chat is None:
                    return
                chat.trigger_mode = None
                if self._chat_is_empty(chat):
                    self._remove_chat_locked(chat_id)
                self._save_locked()
                logger.info("prefs.listen.cleared", chat_id=chat_id)
                return
            chat = self._ensure_chat_locked(chat_id)
            chat.trigger_mode = normalized
            self._save_locked()
            logger.info("prefs.listen.set", chat_id=chat_id, mode=normalized)

    async def clear_listen_mode(self, chat_id: ChannelId) -> None:
        await self.set_listen_mode(chat_id, None)

    async def get_followup_mode(self, chat_id: ChannelId) -> FollowupMode | None:
        async with self._lock:
            self._reload_locked_if_needed()
            chat = self._get_chat_locked(chat_id)
            if chat is None:
                return None
            return normalize_followup_mode(chat.followup_mode)

    async def set_followup_mode(self, chat_id: ChannelId, mode: str | None) -> None:
        normalized = normalize_followup_mode(mode)
        async with self._lock:
            self._reload_for_write_locked()
            chat = self._get_chat_locked(chat_id)
            if normalized is None:
                if chat is None:
                    return
                chat.followup_mode = None
                if self._chat_is_empty(chat):
                    self._remove_chat_locked(chat_id)
                self._save_locked()
                logger.info("prefs.followup.cleared", chat_id=chat_id)
                return
            chat = self._ensure_chat_locked(chat_id)
            chat.followup_mode = normalized
            self._save_locked()
            logger.info("prefs.followup.set", chat_id=chat_id, mode=normalized)

    async def clear_followup_mode(self, chat_id: ChannelId) -> None:
        await self.set_followup_mode(chat_id, None)

    # #297: legacy method aliases preserved so any external/uncovered call
    # site keeps working. Remove in v0.37.0 (#947).
    async def get_trigger_mode(self, chat_id: ChannelId) -> str | None:
        return await self.get_listen_mode(chat_id)

    async def set_trigger_mode(self, chat_id: ChannelId, mode: str | None) -> None:
        await self.set_listen_mode(chat_id, mode)

    async def clear_trigger_mode(self, chat_id: ChannelId) -> None:
        await self.clear_listen_mode(chat_id)

    async def get_context(self, chat_id: ChannelId) -> RunContext | None:
        async with self._lock:
            self._reload_locked_if_needed()
            chat = self._get_chat_locked(chat_id)
            if chat is None:
                return None
            project = _normalize_text(chat.context_project)
            if project is None:
                return None
            branch = _normalize_text(chat.context_branch)
            return RunContext(project=project, branch=branch)

    async def set_context(self, chat_id: ChannelId, context: RunContext | None) -> None:
        end_discussion(chat_id)
        project = _normalize_text(context.project) if context is not None else None
        branch = _normalize_text(context.branch) if context is not None else None
        async with self._lock:
            self._reload_for_write_locked()
            chat = self._get_chat_locked(chat_id)
            if project is None:
                if chat is None:
                    return
                chat.context_project = None
                chat.context_branch = None
                if self._chat_is_empty(chat):
                    self._remove_chat_locked(chat_id)
                self._save_locked()
                return
            chat = self._ensure_chat_locked(chat_id)
            chat.context_project = project
            chat.context_branch = branch
            self._save_locked()

    async def clear_context(self, chat_id: ChannelId) -> None:
        await self.set_context(chat_id, None)

    async def get_engine_override(
        self, chat_id: ChannelId, engine: str
    ) -> EngineOverrides | None:
        engine_key = _normalize_engine_id(engine)
        if engine_key is None:
            return None
        async with self._lock:
            self._reload_locked_if_needed()
            chat = self._get_chat_locked(chat_id)
            if chat is None:
                return None
            override = chat.engine_overrides.get(engine_key)
            return normalize_overrides(override)

    def peek_engine_override(
        self, chat_id: ChannelId, engine: str
    ) -> EngineOverrides | None:
        """From memory: no disk and no wait. Reads and writes change the state
        without awaiting, so this never sees half of one."""
        chat = self._get_chat_locked(chat_id)
        return normalize_overrides(chat.engine_overrides.get(engine)) if chat else None

    async def set_engine_override(
        self,
        chat_id: ChannelId,
        engine: str,
        override: EngineOverrides | None,
        *,
        sets_mode: bool = False,
    ) -> None:
        """``sets_mode``: this is for the permission mode (#1869), whether or not
        it had the value already."""
        engine_key = _normalize_engine_id(engine)
        if engine_key is None:
            return
        normalized = normalize_overrides(override)
        async with self._lock:
            self._reload_for_write_locked()
            chat = self._get_chat_locked(chat_id)
            old = chat.engine_overrides.get(engine_key) if chat is not None else None
            was = getattr(old, "permission_mode", None)
            mode = getattr(normalized, "permission_mode", None)
            if sets_mode or mode != was:
                mode_changed(
                    int(chat_id), None, engine_key, mode, was=was, asked=sets_mode
                )
            if mode != was:
                end_discussion(chat_id, engine=engine_key)
            if normalized is None:
                if chat is None:
                    return
                chat.engine_overrides.pop(engine_key, None)
                if self._chat_is_empty(chat):
                    self._remove_chat_locked(chat_id)
                self._save_locked()
                logger.info(
                    "prefs.override.cleared", chat_id=chat_id, engine=engine_key
                )
                return
            chat = self._ensure_chat_locked(chat_id)
            chat.engine_overrides[engine_key] = normalized
            self._save_locked()
            logger.info(
                "prefs.override.set",
                chat_id=chat_id,
                engine=engine_key,
                model=normalized.model,
                reasoning=normalized.reasoning,
                permission_mode=normalized.permission_mode,
            )

    async def clear_engine_override(self, chat_id: ChannelId, engine: str) -> None:
        await self.set_engine_override(chat_id, engine, None)

    def _get_chat_locked(self, chat_id: ChannelId) -> _ChatPrefs | None:
        return self._state.chats.get(_chat_key(chat_id))

    def _ensure_chat_locked(self, chat_id: ChannelId) -> _ChatPrefs:
        key = _chat_key(chat_id)
        entry = self._state.chats.get(key)
        if entry is not None:
            return entry
        entry = _ChatPrefs()
        self._state.chats[key] = entry
        return entry

    def _chat_is_empty(self, chat: _ChatPrefs) -> bool:
        return (
            _normalize_text(chat.default_engine) is None
            and _normalize_listen_mode(chat.trigger_mode) is None
            and _normalize_text(chat.context_project) is None
            and _normalize_text(chat.context_branch) is None
            and normalize_followup_mode(chat.followup_mode) is None
            and not self._has_engine_overrides(chat.engine_overrides)
        )

    @staticmethod
    def _has_engine_overrides(overrides: dict[str, EngineOverrides]) -> bool:
        for override in overrides.values():
            if normalize_overrides(override) is not None:
                return True
        return False

    def _remove_chat_locked(self, chat_id: ChannelId) -> bool:
        key = _chat_key(chat_id)
        if key not in self._state.chats:
            return False
        del self._state.chats[key]
        return True
