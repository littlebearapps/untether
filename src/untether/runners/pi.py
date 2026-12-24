from __future__ import annotations

import contextlib
import os
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePath
from typing import Any
from uuid import uuid4

import msgspec

from ..backends import EngineBackend, EngineConfig
from ..config import ConfigError
from ..logging import get_logger
from ..model import (
    Action,
    ActionEvent,
    ActionKind,
    ActionLevel,
    ActionPhase,
    CompletedEvent,
    EngineId,
    ResumeToken,
    StartedEvent,
    UntetherEvent,
)
from ..runner import (
    JsonlSubprocessRunner,
    ResumeTokenMixin,
    Runner,
    _rc_label,
    _session_label,
    _stderr_excerpt,
)
from ..schemas import pi as pi_schema
from ..utils import engine_argv
from ..utils.error_display import redact_error_secrets
from ..utils.paths import get_run_base_dir
from ..utils.streams import LongLine
from .run_options import get_run_options
from .tool_actions import tool_kind_and_title

logger = get_logger(__name__)

ENGINE: EngineId = "pi"

_RESUME_RE = re.compile(r"(?im)^\s*`?pi\s+--session\s+(?P<token>.+?)`?\s*$")
# A message by someone else, in the first bytes of a line too long to read (#907).
_LONG_NOT_ANSWER_RE = re.compile(
    rb'\s*\{\s*"type"\s*:\s*"message_end"\s*,\s*"message"\s*:\s*\{'
    rb'\s*"role"\s*:\s*"(?!assistant")'
)

# #1064: Pi's own session-id grammar (``assertValidSessionId`` in
# ``core/session-manager.js``, pi 0.78.0). ``--session <id>`` only looks the
# id (or a prefix of one) up among existing sessions and never writes a file.
_PI_SESSION_ID_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")

# #1300: Pi's own folder variables. This module reads both, so the child must
# get them too, or the two look for sessions in different folders.
_AGENT_DIR_ENV = "PI_CODING_AGENT_DIR"
_SESSION_DIR_ENV = "PI_CODING_AGENT_SESSION_DIR"


def _load_env_extras() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """#409: read [security] env_extra_allow / env_extra_prefix_allow.

    Best-effort — config errors must never block a run, so we swallow
    them and fall back to the built-in defaults. Returns
    ``(extra_exact, extra_prefix)``.
    """
    from ..settings import load_settings_if_exists

    try:
        result = load_settings_if_exists()
        if result is None:
            return ((), ())
        settings, _ = result
        return (
            tuple(settings.security.env_extra_allow),
            tuple(settings.security.env_extra_prefix_allow),
        )
    except Exception:  # noqa: BLE001 — never let config errors block a run
        return ((), ())


@dataclass(slots=True)
class PiStreamState:
    resume: ResumeToken
    allow_id_promotion: bool = False
    pending_actions: dict[str, Action] = field(default_factory=dict)
    last_assistant_text: str | None = None
    last_assistant_error: str | None = None
    last_usage: dict[str, Any] | None = None
    started: bool = False
    note_seq: int = 0
    compaction_seq: int = 0
    compaction_action_id: str | None = None
    # #460: stable action id across an AutoRetryStart/AutoRetryEnd pair so the
    # progress UI updates the same action rather than stacking a new one.
    retry_seq: int = 0
    retry_action_id: str | None = None
    # #1517: "attempt N/M" of the open retry row, for its ✗ title when the
    # next AutoRetryStart (Pi sends one per attempt) closes it.
    retry_label: str | None = None
    # Only the latest low-level run can complete on agent_settled or clean exit.
    agent_ended: bool = False
    # #225: latch once the runner has emitted the JSONL-derived model into
    # meta. Prevents us from re-emitting supplementary StartedEvents on every
    # subsequent message_end when the default-config model path is in use.
    jsonl_model_emitted: bool = False


def _looks_like_session_path(token: str) -> bool:
    if not token:
        return False
    if token.endswith(".jsonl"):
        return True
    if "/" in token or "\\" in token:
        return True
    return token.startswith("~")


def _pi_treats_as_path(value: str) -> bool:
    """Pi 0.78.0 ``resolveSessionPath``: a value with a slash or backslash,
    or ending in ``.jsonl``, is a session *file* (opened, or created if
    missing, relative to the run's cwd); anything else is a session id."""
    return "/" in value or "\\" in value or value.endswith(".jsonl")


def _pi_session_roots() -> tuple[str, ...]:
    """Real paths of the directories Pi keeps session files in: the
    ``sessions`` directory under ``PI_CODING_AGENT_DIR`` and, when set,
    ``PI_CODING_AGENT_SESSION_DIR``."""
    roots = [pi_agent_dir() / "sessions"]
    custom = _custom_session_dir(get_run_base_dir() or Path.cwd())
    if custom is not None:
        roots.append(custom)
    return tuple(os.path.realpath(root) for root in roots)


def check_pi_resume(value: Any) -> str:
    """*value* if Pi may resume it, else ``EngineArgvError`` (#1064).

    Pi resumes by session id or by session-file path, and opens — or
    creates — a file at any path it is given, so a resume line could make it
    write a session file anywhere the service user can (``/tmp/x.jsonl``, a
    URL turned into ``<project>/https:/…``). Accepted:

    - a Pi session id or id prefix (Pi's own grammar) — what Untether saves
      after a run, and what ``pi --session <id>`` looks up natively;
    - an absolute (or ``~/``) path to a ``.jsonl`` file whose real path is
      inside Pi's sessions directory — what Untether hands a new run, and
      what a resume line keeps when Pi never reported an id.
    """
    engine_argv.check_resume(value)
    if not _pi_treats_as_path(value):
        if _PI_SESSION_ID_RE.fullmatch(value) is None:
            raise engine_argv.EngineArgvError("resume", "not_a_session")
        return value
    path = os.path.expanduser(value) if value.startswith("~/") else value
    if (
        "://" in value
        or "\\" in value
        or not path.endswith(".jsonl")
        or not os.path.isabs(path)
    ):
        raise engine_argv.EngineArgvError("resume", "not_a_session")
    real = os.path.realpath(path)
    for root in _pi_session_roots():
        if real != root and os.path.commonpath([real, root]) == root:
            return value
    raise engine_argv.EngineArgvError("resume", "not_a_session")


def _maybe_promote_session_id(state: PiStreamState, session_id: str | None) -> None:
    if not session_id:
        return
    if state.started:
        return
    if not state.allow_id_promotion:
        return
    # For /continue runs the resume value is empty; for fresh runs it's a
    # session path — either way, promotion is allowed when the flag is set.
    if state.resume.value and not _looks_like_session_path(state.resume.value):
        return
    old_value = state.resume.value
    # #1264: the full id. Pi's ids are UUIDv7, so the old 8-hex prefix was
    # a timestamp shared by every session started within ~65 s, and
    # ``--session`` resolves a prefix to the newest match (any project).
    # Short tokens saved before this still resume through that same lookup.
    state.resume = ResumeToken(engine=ENGINE, value=session_id)
    state.allow_id_promotion = False
    logger.info("pi.session.promoted", old=old_value, new=state.resume.value)


def _action_event(
    *,
    phase: ActionPhase,
    action: Action,
    ok: bool | None = None,
    message: str | None = None,
    level: ActionLevel | None = None,
) -> ActionEvent:
    return ActionEvent(
        engine=ENGINE,
        action=action,
        phase=phase,
        ok=ok,
        message=message,
        level=level,
    )


def _format_retry_delay(delay_ms: int) -> str:
    """Render an AutoRetry ``delayMs`` as a compact human string (#460)."""
    if delay_ms >= 1000:
        seconds = delay_ms / 1000
        return f"{seconds:.0f}s" if delay_ms % 1000 == 0 else f"{seconds:.1f}s"
    return f"{delay_ms}ms"


def _extract_text_blocks(content: Any) -> str | None:
    if not isinstance(content, list):
        return None
    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        if item.get("type") != "text":
            continue
        text = item.get("text")
        if isinstance(text, str) and text:
            parts.append(text)
    if not parts:
        return None
    return "".join(parts).strip() or None


def _assistant_error(message: dict[str, Any]) -> str | None:
    stop_reason = message.get("stopReason")
    if stop_reason in {"error", "aborted"}:
        error = message.get("errorMessage")
        if isinstance(error, str) and error:
            return error
        return f"pi run {stop_reason}"
    return None


def _tool_kind_and_title(
    name: str,
    args: dict[str, Any],
) -> tuple[ActionKind, str]:
    return tool_kind_and_title(name, args, path_keys=("path",))


def _last_assistant_message(messages: Any) -> dict[str, Any] | None:
    if not isinstance(messages, list):
        return None
    for item in reversed(messages):
        if isinstance(item, dict) and item.get("role") == "assistant":
            return item
    return None


def _completed_event(state: PiStreamState, *, source: str) -> CompletedEvent:
    ok = state.last_assistant_error is None
    answer = state.last_assistant_text or ""
    logger.info(
        "pi.completed",
        ok=ok,
        error=state.last_assistant_error,
        resume=state.resume.value,
        answer_len=len(answer),
        source=source,
    )
    return CompletedEvent(
        engine=ENGINE,
        ok=ok,
        answer=answer,
        resume=state.resume,
        error=state.last_assistant_error,
        usage=state.last_usage,
    )


def translate_pi_event(
    event: pi_schema.PiEvent,
    *,
    title: str,
    meta: dict[str, Any] | None,
    state: PiStreamState,
) -> list[UntetherEvent]:
    out: list[UntetherEvent] = []
    if isinstance(event, pi_schema.SessionHeader):
        _maybe_promote_session_id(state, event.id)
        if not state.started:
            logger.info("pi.session.started", resume=state.resume.value, title=title)
            out.append(
                StartedEvent(
                    engine=ENGINE,
                    resume=state.resume,
                    title=title,
                    meta=meta or None,
                )
            )
            state.started = True
        return out

    if not state.started:
        logger.info(
            "pi.session.started.implicit",
            resume=state.resume.value,
            event_type=type(event).__name__,
        )
        out.append(
            StartedEvent(
                engine=ENGINE,
                resume=state.resume,
                title=title,
                meta=meta or None,
            )
        )
        state.started = True

    match event:
        case pi_schema.ToolExecutionStart(
            toolCallId=tool_id, toolName=tool_name, args=args
        ):
            if not isinstance(args, dict):
                args = {}
            if isinstance(tool_id, str) and tool_id:
                name = str(tool_name or "tool")
                kind, title_str = _tool_kind_and_title(name, args)
                detail: dict[str, Any] = {"tool_name": name, "args": args}
                if kind == "file_change":
                    path = args.get("path")
                    if path:
                        detail["changes"] = [{"path": str(path), "kind": "update"}]
                action = Action(id=tool_id, kind=kind, title=title_str, detail=detail)
                state.pending_actions[action.id] = action
                out.append(_action_event(phase="started", action=action))
            return out

        case pi_schema.ToolExecutionEnd(
            toolCallId=tool_id, toolName=tool_name, result=result, isError=is_error
        ):
            if isinstance(tool_id, str) and tool_id:
                action = state.pending_actions.pop(tool_id, None)
                name = str(tool_name or "tool")
                if action is None:
                    action = Action(id=tool_id, kind="tool", title=name, detail={})
                detail = dict(action.detail)
                detail["result"] = result
                detail["is_error"] = is_error
                out.append(
                    _action_event(
                        phase="completed",
                        action=Action(
                            id=action.id,
                            kind=action.kind,
                            title=action.title,
                            detail=detail,
                        ),
                        ok=not is_error,
                    )
                )
            return out

        case pi_schema.MessageEnd(message=message):
            if isinstance(message, dict) and message.get("role") == "assistant":
                text = _extract_text_blocks(message.get("content"))
                if text:
                    state.last_assistant_text = text
                usage = message.get("usage")
                if isinstance(usage, dict):
                    state.last_usage = usage
                # #1255: the latest assistant message decides, so a retry's
                # answer clears the failed attempt's error.
                state.last_assistant_error = _assistant_error(message)
                # #225: when the user relies on Pi's default config model (no
                # /model override and no pi.model in untether.toml), SessionHeader
                # was emitted without a model in meta. Pi's message_end carries
                # the actual model used (e.g. "gpt-5.4"); extract it once per
                # session and emit a supplementary StartedEvent so the footer
                # picks it up via ProgressTracker.note_event's meta merge.
                if not state.jsonl_model_emitted and (
                    meta is None or not meta.get("model")
                ):
                    jsonl_model = message.get("model")
                    if isinstance(jsonl_model, str) and jsonl_model:
                        jsonl_meta: dict[str, Any] = {"model": jsonl_model}
                        jsonl_provider = message.get("provider")
                        if isinstance(jsonl_provider, str) and jsonl_provider:
                            jsonl_meta.setdefault("provider", jsonl_provider)
                        out.append(
                            StartedEvent(
                                engine=ENGINE,
                                resume=state.resume,
                                title=title,
                                meta=jsonl_meta,
                            )
                        )
                        state.jsonl_model_emitted = True
            return out

        case pi_schema.AgentStart():
            state.agent_ended = False
            return out

        case pi_schema.AgentEnd(messages=messages):
            # #1255: agent_end closes one low-level run; Pi may still retry,
            # compact-and-retry or run queued messages. Record the outcome and
            # complete on agent_settled, or at process exit for Pi < 0.80.5.
            assistant = _last_assistant_message(messages)
            if assistant:
                text = _extract_text_blocks(assistant.get("content"))
                if text:
                    state.last_assistant_text = text
                usage = assistant.get("usage")
                if isinstance(usage, dict):
                    state.last_usage = usage
                state.last_assistant_error = _assistant_error(assistant)
            state.agent_ended = True
            return out

        case pi_schema.AgentSettled():
            # Settled without a matching agent_end for this run: leave
            # it to the stream-end path, which reports the missing agent_end.
            if state.agent_ended:
                out.append(_completed_event(state, source="agent_settled"))
            return out

        case pi_schema.CompactionStart(reason=reason):
            state.compaction_seq += 1
            action_id = f"compaction_{state.compaction_seq}"
            state.compaction_action_id = action_id
            reason_str = f" ({reason})" if reason else ""
            out.append(
                _action_event(
                    phase="started",
                    action=Action(
                        id=action_id,
                        kind="note",
                        title=f"compacting context…{reason_str}",
                        detail={},
                    ),
                )
            )
            return out

        case pi_schema.CompactionEnd(
            result=result, aborted=aborted, errorMessage=compaction_error
        ):
            action_id = (
                state.compaction_action_id or f"compaction_{state.compaction_seq}"
            )
            state.compaction_action_id = None
            tokens_before = None
            if isinstance(result, dict):
                tokens_before = result.get("tokensBefore")
            failed = bool(aborted or compaction_error)
            if aborted:
                title = "context compaction aborted"
            elif compaction_error:
                title = "context compaction failed"
            elif tokens_before:
                title = f"context compacted ({tokens_before:,} tokens)"
            else:
                title = "context compacted"
            detail: dict[str, Any] = {"result": result} if result else {}
            if not failed:
                # #1182: the event the session compaction count counts.
                detail["compaction"] = True
            out.append(
                _action_event(
                    phase="completed",
                    action=Action(
                        id=action_id,
                        kind="note",
                        title=title,
                        detail=detail,
                    ),
                    ok=not failed,
                )
            )
            return out

        case pi_schema.AutoRetryStart(
            attempt=attempt,
            maxAttempts=max_attempts,
            delayMs=delay_ms,
            errorMessage=error_message,
        ):
            # #460: surface transient provider retries so they're visible in
            # Telegram and the liveness watchdog sees event activity at each
            # retry boundary (rather than mistaking the backoff gap for a stall).
            if state.retry_action_id is not None:
                # #1517: a new start means the open attempt failed; Pi sends a
                # single auto_retry_end for the whole sequence.
                label = (
                    f"retry {state.retry_label} failed"
                    if state.retry_label
                    else "retry failed"
                )
                out.append(
                    _action_event(
                        phase="completed",
                        action=Action(
                            id=state.retry_action_id,
                            kind="note",
                            title=label,
                            detail={},
                        ),
                        ok=False,
                    )
                )
            state.retry_seq += 1
            action_id = f"retry_{state.retry_seq}"
            state.retry_action_id = action_id
            bits: list[str] = []
            state.retry_label = None
            if attempt is not None:
                state.retry_label = (
                    f"attempt {attempt}/{max_attempts}"
                    if max_attempts
                    else f"attempt {attempt}"
                )
                bits.append(state.retry_label)
            if delay_ms:
                bits.append(f"~{_format_retry_delay(delay_ms)} delay")
            suffix = f" ({', '.join(bits)})" if bits else ""
            retry_detail: dict[str, Any] = {}
            if error_message:
                # #1516: provider text can quote a URL with a token in its query.
                retry_detail["error"] = redact_error_secrets(error_message)
            out.append(
                _action_event(
                    phase="started",
                    action=Action(
                        id=action_id,
                        kind="note",
                        title=f"retrying provider{suffix}",
                        detail=retry_detail,
                    ),
                )
            )
            return out

        case pi_schema.AutoRetryEnd(success=success, finalError=final_error):
            action_id = state.retry_action_id or f"retry_{state.retry_seq}"
            state.retry_action_id = None
            state.retry_label = None
            final_error = (
                redact_error_secrets(final_error) if final_error else final_error
            )
            if success:
                retry_title = "retry succeeded"
                retry_ok = True
            else:
                retry_title = (
                    f"retry exhausted: {final_error}"
                    if final_error
                    else "retry exhausted"
                )
                retry_ok = False
            out.append(
                _action_event(
                    phase="completed",
                    action=Action(
                        id=action_id,
                        kind="note",
                        title=retry_title,
                        detail={"final_error": final_error} if final_error else {},
                    ),
                    ok=retry_ok,
                )
            )
            return out

        case _:
            logger.debug(
                "pi.event.unrecognised",
                event_type=type(event).__name__,
            )
            return out


class PiRunner(ResumeTokenMixin, JsonlSubprocessRunner):
    engine: EngineId = ENGINE
    resume_re: re.Pattern[str] = _RESUME_RE
    session_title: str = "pi"
    logger = logger

    def __init__(
        self,
        *,
        extra_args: list[str],
        model: str | None,
        provider: str | None,
    ) -> None:
        self.extra_args = extra_args
        self.model = model
        self.provider = provider

    def format_resume(self, token: ResumeToken) -> str:
        if token.engine != ENGINE:
            raise RuntimeError(f"resume token is for engine {token.engine!r}")
        return f"`pi --session {self._quote_token(token.value)}`"

    def run(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        return super().run(prompt, resume)

    def extract_resume(self, text: str | None) -> ResumeToken | None:
        if not text:
            return None
        found: str | None = None
        for match in self.resume_re.finditer(text):
            token = match.group("token")
            if not token:
                continue
            token = token.strip()
            if len(token) >= 2 and token[0] == token[-1] and token[0] in {'"', "'"}:
                token = token[1:-1]
            found = token
        if not found:
            return None
        return ResumeToken(engine=self.engine, value=found)

    def command(self) -> str:
        return "pi"

    def check_resume_value(self, value: Any) -> str:
        return check_pi_resume(value)

    def build_args(
        self,
        prompt: str,
        resume: ResumeToken | None,
        *,
        state: PiStreamState,
    ) -> list[str]:
        run_options = get_run_options()
        args: list[str] = [*self.extra_args, "--print", "--mode", "json"]
        if self.provider:
            args.extend(["--provider", self.provider])
        model = self.model
        if run_options is not None and run_options.model:
            model = run_options.model
        # #1034: validated only. Pi's own parser (0.78.0) has no
        # `--model=` / `--session=` form — it takes the next token as the
        # value unconditionally — so the separate token stays.
        if model:
            args.extend(["--model", engine_argv.check_model(model)])
        if run_options is not None and run_options.reasoning:
            # #1519: Pi gives an explicit --thinking precedence over a
            # `--model id:<level>` suffix, so /reasoning wins over it.
            level = engine_argv.check_reasoning(run_options.reasoning)
            args.extend(["--thinking", level])
        if state.resume.is_continue:
            args.append("--continue")
        else:
            args.extend(["--session", self.check_resume_value(state.resume.value)])
        # #1781: the prompt goes on stdin (base ``stdin_payload``). Linux caps
        # one argument at 128 KiB, and Pi reads a leading ``-`` or ``@`` in
        # argv as a flag or a file.
        return args

    def env(self, *, state: PiStreamState) -> dict[str, str] | None:
        # #198: allowlist filter — Pi subprocess no longer inherits the
        # parent's full environment. See `utils/env_policy.py` for the
        # canonical list + extension notes. #409: thread per-deployment
        # extras from [security] env_extra_allow / env_extra_prefix_allow.
        from ..utils.env_policy import (
            filtered_env,
            log_dropped_once,
            log_user_extensions_once,
        )

        extra_exact, extra_prefix = _load_env_extras()
        log_user_extensions_once(extra_exact, extra_prefix)
        env = filtered_env(
            extra_allow=(*extra_exact, _AGENT_DIR_ENV, _SESSION_DIR_ENV),
            extra_prefix=extra_prefix,
        )
        log_dropped_once(ENGINE, os.environ, env)
        env.setdefault("NO_COLOR", "1")
        env.setdefault("CI", "1")
        return env

    def new_state(self, prompt: str, resume: ResumeToken | None) -> PiStreamState:
        if resume is None:
            session_path = self._new_session_path()
            token = ResumeToken(engine=ENGINE, value=session_path)
            return PiStreamState(
                resume=token,
                allow_id_promotion=True,
            )
        return PiStreamState(resume=resume, allow_id_promotion=resume.is_continue)

    def translate(
        self,
        data: pi_schema.PiEvent,
        *,
        state: PiStreamState,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
    ) -> list[UntetherEvent]:
        meta: dict[str, Any] = {"cwd": os.getcwd()}
        model = self.model
        run_options = get_run_options()
        if run_options is not None and run_options.model:
            model = run_options.model
        if model:
            meta["model"] = model
        if run_options is not None and run_options.reasoning:
            meta["effort"] = run_options.reasoning
        if self.provider:
            meta["provider"] = self.provider
        return translate_pi_event(
            data,
            title=self.session_title,
            meta=meta or None,
            state=state,
        )

    def decode_jsonl(
        self,
        *,
        line: bytes,
    ) -> pi_schema.PiEvent:
        return pi_schema.decode_event(line)

    def decode_error_events(
        self,
        *,
        raw: str,
        line: str,
        error: Exception,
        state: PiStreamState,
    ) -> list[UntetherEvent]:
        if isinstance(error, msgspec.DecodeError):
            # #1385: a type this schema doesn't declare is a newer Pi's
            # event, not a broken line: skip it quietly.
            unknown = pi_schema.unknown_event_type(line)
            if unknown is not None:
                self.get_logger().debug("pi.event.unknown_type", event_type=unknown)
                return []
            self.get_logger().warning(
                "jsonl.msgspec.invalid",
                tag=self.tag(),
                error=str(error),
                error_type=error.__class__.__name__,
            )
            return []
        return super().decode_error_events(
            raw=raw,
            line=line,
            error=error,
            state=state,
        )

    def long_line_events(
        self, line: LongLine, *, state: PiStreamState
    ) -> list[UntetherEvent]:
        # #907: agent_end repeats every message of the run, images included.
        # Each came in its own message_end, so the outcome is already known.
        if line.event_type == "agent_end":
            state.agent_ended = True
            return []
        if line.event_type == "message_end" and not _LONG_NOT_ANSWER_RE.match(line):
            # Pi's own message was the one skipped, as far as can be told: an
            # earlier answer must not pass for it. A later message or a
            # readable agent_end wins.
            state.last_assistant_error = "Pi's last message was too long to read"
        # The only others Untether reads that can be long; the rest
        # (turn_end, message_start, …) repeat them.
        if line.event_type in ("message_end", "tool_execution_end"):
            return super().long_line_events(line, state=state)
        return []

    def process_error_events(
        self,
        rc: int,
        *,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
        state: PiStreamState,
        stderr_lines: list[str] | None = None,
    ) -> list[UntetherEvent]:
        parts = [f"pi failed ({_rc_label(rc)})."]
        session = _session_label(found_session, resume)
        if session:
            parts.append(f"session: {session}")
        excerpt = _stderr_excerpt(stderr_lines)
        if excerpt:
            parts.append(excerpt)
        message = "\n".join(parts)
        logger.error("pi.process.failed", rc=rc, resume=state.resume.value)
        resume_for_completed = found_session or resume or state.resume
        return [
            self.note_event(message, state=state),
            CompletedEvent(
                engine=ENGINE,
                ok=False,
                answer=state.last_assistant_text or "",
                resume=resume_for_completed,
                error=message,
                usage=state.last_usage,
            ),
        ]

    def stream_end_events(
        self,
        *,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
        state: PiStreamState,
        stderr_lines: list[str] | None = None,
    ) -> list[UntetherEvent]:
        # #1255: Pi < 0.80.5 has no agent_settled, so exit is its settle point.
        if state.agent_ended:
            return [_completed_event(state, source="exit")]
        resume_for_completed = found_session or resume or state.resume
        resumed = resume is not None
        # #565: Untether was blind to *why* Pi exited on this path — the old
        # hardcoded "finished without an agent_end event" message hid both the
        # failure category and Pi's own stderr. Distinguish two cases:
        #   * zero translated events (rc=0, ~1.5s) → a startup/early-exit crash,
        #     e.g. MCP servers still cold while a resumed session rehydrates
        #     tool state (the real, transient cause behind the original report).
        #   * events seen but no agent_end → a genuinely truncated stream.
        # ``state.started`` flips True on the first translated event, so it is a
        # reliable "did Pi produce anything?" signal without threading the raw
        # JSONL line count through the polymorphic call.
        if not state.started:
            opener = (
                "pi exited cleanly (rc=0) but produced no events — likely a "
                "startup/early-exit failure (e.g. MCP servers still connecting)"
            )
            if resumed:
                opener += "; the session may have failed to load on resume"
            parts = [opener + "."]
        else:
            parts = ["pi finished without an agent_end event"]
        session = _session_label(found_session, resume)
        if session:
            parts.append(f"session: {session}")
        excerpt = _stderr_excerpt(stderr_lines)
        if excerpt:
            parts.append(excerpt)
        message = "\n".join(parts)
        logger.warning(
            "pi.stream.no_agent_end",
            resume=state.resume.value,
            had_events=state.started,
            resumed=resumed,
        )
        return [
            CompletedEvent(
                engine=ENGINE,
                ok=False,
                answer=state.last_assistant_text or "",
                resume=resume_for_completed,
                error=message,
                usage=state.last_usage,
            )
        ]

    def _new_session_path(self) -> str:
        cwd = get_run_base_dir() or Path.cwd()
        session_dir = _default_session_dir(cwd)
        # #207: 0o700 keeps Pi session JSONL out of reach of other users on
        # shared hosts. mkdir's mode arg is ignored for existing dirs, so
        # chmod the directory after to also tighten any pre-existing one.
        session_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        # A folder the user chose keeps the permissions they gave it (#1300).
        if not os.environ.get(_SESSION_DIR_ENV):
            with contextlib.suppress(OSError):
                session_dir.chmod(0o700)
        timestamp = datetime.now(UTC).isoformat()
        safe_timestamp = timestamp.replace(":", "-").replace(".", "-")
        token = uuid4().hex
        filename = f"{safe_timestamp}_{token}.jsonl"
        return str(session_dir / filename)

    def _quote_token(self, token: str) -> str:
        if not token:
            return token
        needs_quotes = any(ch.isspace() for ch in token)
        if not needs_quotes and '"' not in token:
            return token
        escaped = token.replace('"', '\\"')
        return f'"{escaped}"'


def pi_agent_dir() -> Path:
    """Pi's config folder: where its login, settings and sessions live."""
    agent_dir = os.environ.get(_AGENT_DIR_ENV)
    return Path(agent_dir).expanduser() if agent_dir else Path.home() / ".pi" / "agent"


def _custom_session_dir(cwd: PurePath) -> Path | None:
    """``PI_CODING_AGENT_SESSION_DIR``; like Pi, relative to the run's cwd."""
    custom = os.environ.get(_SESSION_DIR_ENV)
    return Path(cwd, Path(custom).expanduser()) if custom else None


def _default_session_dir(cwd: PurePath) -> Path:
    # #1300: with a custom folder Pi keeps sessions directly in it, and
    # ``--session <id>`` searches nowhere else (pi 1.10.0 ``findById``).
    custom = _custom_session_dir(cwd)
    if custom is not None:
        return custom
    base = pi_agent_dir()
    cwd_str = str(cwd).lstrip("/\\")
    safe_path_part = cwd_str.translate(str.maketrans({"/": "-", "\\": "-", ":": "-"}))
    safe_path = f"--{safe_path_part}--"
    return base / "sessions" / safe_path


def build_runner(config: EngineConfig, config_path: Path) -> Runner:
    extra_args_value = config.get("extra_args")
    if extra_args_value is None:
        extra_args = []
    elif isinstance(extra_args_value, list) and all(
        isinstance(x, str) for x in extra_args_value
    ):
        extra_args = list(extra_args_value)
    else:
        logger.warning(
            "pi.config.invalid",
            error="extra_args must be a list of strings",
            config_path=str(config_path),
        )
        raise ConfigError(
            f"Invalid `pi.extra_args` in {config_path}; expected a list of strings."
        )

    model = config.get("model")
    if model is not None and not isinstance(model, str):
        logger.warning(
            "pi.config.invalid",
            error="model must be a string",
            config_path=str(config_path),
        )
        raise ConfigError(f"Invalid `pi.model` in {config_path}; expected a string.")
    if model:
        problem = engine_argv.model_problem(model)
        if problem is not None:  # #1034
            raise ConfigError(
                f"Invalid `pi.model` in {config_path}; a model id {problem}."
            )

    provider = config.get("provider")
    if provider is not None and not isinstance(provider, str):
        logger.warning(
            "pi.config.invalid",
            error="provider must be a string",
            config_path=str(config_path),
        )
        raise ConfigError(f"Invalid `pi.provider` in {config_path}; expected a string.")

    return PiRunner(
        extra_args=extra_args,
        model=model,
        provider=provider,
    )


BACKEND = EngineBackend(
    id="pi",
    build_runner=build_runner,
    cli_cmd="pi",
    install_cmd="npm install -g @earendil-works/pi-coding-agent",
)
