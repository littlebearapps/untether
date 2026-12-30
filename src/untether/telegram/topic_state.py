from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import msgspec

from ..arrival_mode import mode_changed
from ..context import RunContext
from ..logging import get_logger
from ..model import ResumeToken
from ..utils.antigravity_plan import end_discussion
from .engine_overrides import EngineOverrides, normalize_overrides
from .followup_mode import FollowupMode, normalize_followup_mode
from .state_store import (
    JsonStateStore,
    engine_slots,
    save_session,
    saved_session,
    session_kept_elsewhere,
    slots_naming,
)

logger = get_logger(__name__)

STATE_VERSION = 1
STATE_FILENAME = "telegram_topics_state.json"


@dataclass(frozen=True, slots=True)
class TopicThreadSnapshot:
    chat_id: int
    thread_id: int
    context: RunContext | None
    sessions: dict[str, str]
    topic_title: str | None
    default_engine: str | None


class _ContextState(msgspec.Struct, forbid_unknown_fields=False):
    project: str | None = None
    branch: str | None = None


class _SessionState(msgspec.Struct, forbid_unknown_fields=False):
    resume: str


class _ThreadState(msgspec.Struct, forbid_unknown_fields=False):
    context: _ContextState | None = None
    sessions: dict[str, _SessionState] = msgspec.field(default_factory=dict)
    topic_title: str | None = None
    default_engine: str | None = None
    trigger_mode: str | None = None
    engine_overrides: dict[str, EngineOverrides] = msgspec.field(default_factory=dict)
    # #775: per-topic follow-up mode override ("queue" | "steer").
    followup_mode: str | None = None


class _TopicState(msgspec.Struct, forbid_unknown_fields=False):
    version: int
    threads: dict[str, _ThreadState] = msgspec.field(default_factory=dict)


def resolve_state_path(config_path: Path) -> Path:
    return config_path.with_name(STATE_FILENAME)


def _thread_key(chat_id: int, thread_id: int) -> str:
    return f"{chat_id}:{thread_id}"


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


def _context_from_state(state: _ContextState | None) -> RunContext | None:
    if state is None:
        return None
    project = _normalize_text(state.project)
    branch = _normalize_text(state.branch)
    if project is None and branch is None:
        return None
    return RunContext(project=project, branch=branch)


def _context_to_state(context: RunContext | None) -> _ContextState | None:
    if context is None:
        return None
    project = _normalize_text(context.project)
    branch = _normalize_text(context.branch)
    if project is None and branch is None:
        return None
    return _ContextState(project=project, branch=branch)


def _new_state() -> _TopicState:
    return _TopicState(version=STATE_VERSION, threads={})


class TopicStateStore(JsonStateStore[_TopicState]):
    def __init__(self, path: Path) -> None:
        super().__init__(
            path,
            version=STATE_VERSION,
            state_type=_TopicState,
            state_factory=_new_state,
            log_prefix="telegram.topic_state",
            logger=logger,
        )

    async def get_thread(
        self, chat_id: int, thread_id: int
    ) -> TopicThreadSnapshot | None:
        async with self._lock:
            self._reload_locked_if_needed()
            thread = self._get_thread_locked(chat_id, thread_id)
            if thread is None:
                return None
            return self._snapshot_locked(thread, chat_id, thread_id)

    async def get_context(self, chat_id: int, thread_id: int) -> RunContext | None:
        async with self._lock:
            self._reload_locked_if_needed()
            thread = self._get_thread_locked(chat_id, thread_id)
            if thread is None:
                return None
            return _context_from_state(thread.context)

    async def set_context(
        self,
        chat_id: int,
        thread_id: int,
        context: RunContext,
        *,
        topic_title: str | None = None,
    ) -> bool:
        """False when it wasn't saved: the file can't be read now (#1277). What
        isn't saved doesn't count in memory either (#1949)."""
        end_discussion(chat_id, thread_id)
        async with self._lock:
            self._reload_locked_if_needed()
            if not self._loaded:
                return False
            thread = self._ensure_thread_locked(chat_id, thread_id)
            before = thread.context, thread.topic_title
            thread.context = _context_to_state(context)
            if topic_title is not None:
                thread.topic_title = topic_title
            try:
                self._save_locked()
            except OSError:
                thread.context, thread.topic_title = before
                raise
            logger.debug(
                "topic_state.context.set",
                chat_id=chat_id,
                thread_id=thread_id,
                project=context.project,
            )
            return True

    async def set_topic_title(self, chat_id: int, thread_id: int, title: str) -> None:
        """The name Telegram shows now; the binding stays as it is."""
        async with self._lock:
            self._reload_locked_if_needed()
            self._ensure_thread_locked(chat_id, thread_id).topic_title = title
            self._save_locked()

    async def clear_context(self, chat_id: int, thread_id: int) -> None:
        end_discussion(chat_id, thread_id)
        async with self._lock:
            self._reload_locked_if_needed()
            thread = self._get_thread_locked(chat_id, thread_id)
            if thread is None:
                return
            thread.context = None
            self._save_locked()

    async def get_session_resume(
        self,
        chat_id: int,
        thread_id: int,
        engine: str,
        *,
        context: RunContext | None = None,
    ) -> ResumeToken | None:
        async with self._lock:
            self._reload_locked_if_needed()
            thread = self._get_thread_locked(chat_id, thread_id)
            if thread is None:
                return None
            resume = saved_session(thread.sessions, engine, context)
            return ResumeToken(engine=engine, value=resume) if resume else None

    async def session_kept_elsewhere(
        self, chat_id: int, thread_id: int, engine: str, context: RunContext | None
    ) -> RunContext | None:
        async with self._lock:
            self._reload_locked_if_needed()
            thread = self._get_thread_locked(chat_id, thread_id)
            sessions = thread.sessions if thread is not None else {}
            return session_kept_elsewhere(sessions, engine, context)

    async def get_default_engine(self, chat_id: int, thread_id: int) -> str | None:
        async with self._lock:
            self._reload_locked_if_needed()
            thread = self._get_thread_locked(chat_id, thread_id)
            if thread is None:
                return None
            return _normalize_text(thread.default_engine)

    async def get_listen_mode(self, chat_id: int, thread_id: int) -> str | None:
        async with self._lock:
            self._reload_locked_if_needed()
            thread = self._get_thread_locked(chat_id, thread_id)
            if thread is None:
                return None
            return _normalize_listen_mode(thread.trigger_mode)

    # #297: legacy alias preserved for one release cycle.
    async def get_trigger_mode(self, chat_id: int, thread_id: int) -> str | None:
        return await self.get_listen_mode(chat_id, thread_id)

    async def get_engine_override(
        self, chat_id: int, thread_id: int, engine: str
    ) -> EngineOverrides | None:
        engine_key = _normalize_engine_id(engine)
        if engine_key is None:
            return None
        async with self._lock:
            self._reload_locked_if_needed()
            thread = self._get_thread_locked(chat_id, thread_id)
            if thread is None:
                return None
            override = thread.engine_overrides.get(engine_key)
            return normalize_overrides(override)

    def peek_engine_override(
        self, chat_id: int, thread_id: int, engine: str
    ) -> EngineOverrides | None:
        """From memory, as ``ChatPrefsStore.peek_engine_override``."""
        thread = self._get_thread_locked(chat_id, thread_id)
        if thread is None:
            return None
        return normalize_overrides(thread.engine_overrides.get(engine))

    async def set_default_engine(
        self, chat_id: int, thread_id: int, engine: str | None
    ) -> None:
        end_discussion(chat_id, thread_id)
        normalized = _normalize_text(engine)
        async with self._lock:
            self._reload_locked_if_needed()
            thread = self._ensure_thread_locked(chat_id, thread_id)
            thread.default_engine = normalized
            self._save_locked()

    async def clear_default_engine(self, chat_id: int, thread_id: int) -> None:
        await self.set_default_engine(chat_id, thread_id, None)

    async def set_listen_mode(
        self, chat_id: int, thread_id: int, mode: str | None
    ) -> None:
        normalized = _normalize_listen_mode(mode)
        async with self._lock:
            self._reload_locked_if_needed()
            thread = self._ensure_thread_locked(chat_id, thread_id)
            thread.trigger_mode = normalized
            self._save_locked()

    async def clear_listen_mode(self, chat_id: int, thread_id: int) -> None:
        await self.set_listen_mode(chat_id, thread_id, None)

    async def get_followup_mode(
        self, chat_id: int, thread_id: int
    ) -> FollowupMode | None:
        async with self._lock:
            self._reload_locked_if_needed()
            thread = self._get_thread_locked(chat_id, thread_id)
            if thread is None:
                return None
            return normalize_followup_mode(thread.followup_mode)

    async def set_followup_mode(
        self, chat_id: int, thread_id: int, mode: str | None
    ) -> None:
        normalized = normalize_followup_mode(mode)
        async with self._lock:
            self._reload_locked_if_needed()
            thread = self._ensure_thread_locked(chat_id, thread_id)
            thread.followup_mode = normalized
            self._save_locked()

    async def clear_followup_mode(self, chat_id: int, thread_id: int) -> None:
        await self.set_followup_mode(chat_id, thread_id, None)

    # #297: legacy aliases preserved for one release cycle.
    async def set_trigger_mode(
        self, chat_id: int, thread_id: int, mode: str | None
    ) -> None:
        await self.set_listen_mode(chat_id, thread_id, mode)

    async def clear_trigger_mode(self, chat_id: int, thread_id: int) -> None:
        await self.clear_listen_mode(chat_id, thread_id)

    async def set_engine_override(
        self,
        chat_id: int,
        thread_id: int,
        engine: str,
        override: EngineOverrides | None,
        *,
        sets_mode: bool = False,
    ) -> None:
        """``sets_mode``: as ``ChatPrefsStore.set_engine_override``."""
        engine_key = _normalize_engine_id(engine)
        if engine_key is None:
            return
        normalized = normalize_overrides(override)
        async with self._lock:
            self._reload_locked_if_needed()
            thread = self._ensure_thread_locked(chat_id, thread_id)
            old = thread.engine_overrides.get(engine_key)
            # Never read: the strictest, for the messages that wait (#1869).
            was = getattr(old, "permission_mode", None) if self.known else "plan"
            mode = getattr(normalized, "permission_mode", None)
            if sets_mode or mode != was:
                mode_changed(
                    chat_id, thread_id, engine_key, mode, was=was, asked=sets_mode
                )
            if mode != was:
                end_discussion(chat_id, thread_id, engine=engine_key)
            if normalized is None:
                thread.engine_overrides.pop(engine_key, None)
            else:
                thread.engine_overrides[engine_key] = normalized
            self._save_locked()

    async def clear_engine_override(
        self, chat_id: int, thread_id: int, engine: str
    ) -> None:
        await self.set_engine_override(chat_id, thread_id, engine, None)

    async def set_session_resume(
        self,
        chat_id: int,
        thread_id: int,
        token: ResumeToken,
        *,
        context: RunContext | None = None,
    ) -> None:
        async with self._lock:
            self._reload_locked_if_needed()
            thread = self._ensure_thread_locked(chat_id, thread_id)
            state = _SessionState(resume=token.value)
            save_session(thread.sessions, token.engine, context, state)
            self._save_locked()
            logger.debug(
                "topic_state.session.saved",
                chat_id=chat_id,
                thread_id=thread_id,
                engine=token.engine,
            )

    async def clear_sessions(self, chat_id: int, thread_id: int) -> None:
        async with self._lock:
            self._reload_locked_if_needed()
            thread = self._get_thread_locked(chat_id, thread_id)
            if thread is None:
                return
            thread.sessions = {}
            self._save_locked()
            logger.debug(
                "topic_state.sessions.cleared",
                chat_id=chat_id,
                thread_id=thread_id,
            )

    async def clear_engine_session(
        self,
        chat_id: int,
        thread_id: int,
        engine: str,
        *,
        resume: str | None = None,
        context: RunContext | None = None,
    ) -> bool:
        """Clear the saved session for a specific engine in a topic thread.

        With ``resume``, clear only when that is ``context``'s saved session
        (#1052, #1843).
        Returns whether a session was removed.
        """
        async with self._lock:
            self._reload_locked_if_needed()
            thread = self._get_thread_locked(chat_id, thread_id)
            if thread is None:
                return False
            slots = engine_slots(thread.sessions, engine)
            if not slots:
                return False
            saved = thread.sessions[slots[-1]]
            if resume is not None:
                slots = slots_naming(thread.sessions, engine, context, resume)
            if not slots:
                logger.info(
                    "topic_state.session.clear_skipped",
                    chat_id=chat_id,
                    thread_id=thread_id,
                    engine=engine,
                    reason="not_saved_session",
                    resume=resume,
                    saved=saved.resume,
                )
                return False
            for slot in slots:
                saved = thread.sessions.pop(slot)
            self._save_locked()
            logger.info(
                "topic_state.session.cleared",
                chat_id=chat_id,
                thread_id=thread_id,
                engine=engine,
                resume=saved.resume,
            )
            return True

    async def delete_thread(self, chat_id: int, thread_id: int) -> None:
        end_discussion(chat_id, thread_id)
        async with self._lock:
            self._reload_locked_if_needed()
            key = _thread_key(chat_id, thread_id)
            if key not in self._state.threads:
                return
            self._state.threads.pop(key, None)
            self._save_locked()
            logger.debug(
                "topic_state.thread.deleted",
                chat_id=chat_id,
                thread_id=thread_id,
            )

    async def find_thread_for_context(
        self, chat_id: int, context: RunContext
    ) -> int | None:
        async with self._lock:
            self._reload_locked_if_needed()
            target_project = _normalize_text(context.project)
            target_branch = _normalize_text(context.branch)
            for raw_key, thread in self._state.threads.items():
                if not raw_key.startswith(f"{chat_id}:"):
                    continue
                parsed = _context_from_state(thread.context)
                if parsed is None:
                    continue
                if parsed.project != target_project or parsed.branch != target_branch:
                    continue
                try:
                    _, thread_str = raw_key.split(":", 1)
                    return int(thread_str)
                except ValueError:
                    continue
            return None

    def _snapshot_locked(
        self, thread: _ThreadState, chat_id: int, thread_id: int
    ) -> TopicThreadSnapshot:
        sessions = {
            slot.split("@", 1)[0]: entry.resume
            for slot, entry in thread.sessions.items()
            if entry.resume
        }
        return TopicThreadSnapshot(
            chat_id=chat_id,
            thread_id=thread_id,
            context=_context_from_state(thread.context),
            sessions=sessions,
            topic_title=thread.topic_title,
            default_engine=_normalize_text(thread.default_engine),
        )

    def _get_thread_locked(self, chat_id: int, thread_id: int) -> _ThreadState | None:
        return self._state.threads.get(_thread_key(chat_id, thread_id))

    def _ensure_thread_locked(self, chat_id: int, thread_id: int) -> _ThreadState:
        key = _thread_key(chat_id, thread_id)
        entry = self._state.threads.get(key)
        if entry is not None:
            return entry
        entry = _ThreadState()
        self._state.threads[key] = entry
        return entry
