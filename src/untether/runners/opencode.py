"""OpenCode CLI runner.

This runner integrates with the OpenCode CLI (https://github.com/anomalyco/opencode).

OpenCode outputs JSON events in a streaming format with types:
- step_start: Marks the beginning of a processing step
- tool_use: Tool invocation with input/output
- text: Text output from the model
- step_finish: Marks the end of a step (with reason: "stop" or "tool-calls")

Session IDs use the format: ses_XXXX (e.g., ses_494719016ffe85dkDMj0FPRbHK)
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import anyio
import msgspec

from ..backends import EngineBackend, EngineConfig
from ..config import ConfigError
from ..events import EventFactory
from ..live_sessions import session_run_context
from ..logging import get_logger
from ..model import (
    Action,
    ActionEvent,
    ActionKind,
    CompletedEvent,
    EngineId,
    ResumeToken,
    StartedEvent,
    UntetherEvent,
)
from ..runner import (
    ERROR_EXPLAINED_KEY,
    PRESPAWN_BLOCKED_KEY,
    JsonlSubprocessRunner,
    ResumeTokenMixin,
    Runner,
    _rc_label,
    _session_label,
    _stderr_excerpt,
)
from ..schemas import opencode as opencode_schema
from ..utils import engine_argv
from ..utils.env_policy import (
    NETWORK_ENV_NAMES,
    apply_run_env,
    filtered_env,
    load_env_extras,
    log_dropped_once,
    log_user_extensions_once,
)
from ..utils.paths import get_run_context, relativize_path
from ..utils.subprocess import manage_subprocess
from .run_options import get_run_options
from .tool_actions import tool_input_path, tool_kind_and_title

logger = get_logger(__name__)

ENGINE: EngineId = "opencode"

# #1241 (D1): provider credential names that don't end in ``_API_KEY``
# (those pass by suffix in ``OpenCodeRunner.env``). Snapshot taken
# 2026-11-18 from opencode-ai 1.19.6: the 34 non-suffix ``env`` names in
# its bundled models.dev provider catalogue, plus the names its Bedrock /
# Vertex / SAP AI Core loaders read directly (AWS_PROFILE ... AICORE_*).
# Refresh with each OpenCode drift check; anything missing goes in
# ``[security] env_extra_allow``.
_OPENCODE_PROVIDER_ENV: tuple[str, ...] = (
    "ABLIT_KEY",
    "AICORE_SERVICE_KEY",
    "AWS_ACCESS_KEY_ID",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_REGION",
    "AWS_SECRET_ACCESS_KEY",
    "AZURE_COGNITIVE_SERVICES_RESOURCE_NAME",
    "AZURE_RESOURCE_NAME",
    "BAILING_API_TOKEN",
    "CLARIFAI_PAT",
    "CLOUDFLARE_ACCOUNT_ID",
    "CLOUDFLARE_API_TOKEN",
    "CLOUDFLARE_GATEWAY_ID",
    "DATABRICKS_HOST",
    "DATABRICKS_TOKEN",
    "DIGITALOCEAN_ACCESS_TOKEN",
    "FRIENDLI_TOKEN",
    "GITHUB_TOKEN",
    "GITLAB_TOKEN",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_VERTEX_LOCATION",
    "GOOGLE_VERTEX_PROJECT",
    "HF_TOKEN",
    "INFOMANIAK_PRODUCT_ID",
    "MODAL_PROXY_TOKEN",
    "NEON_AI_GATEWAY_BASE_URL",
    "NEON_AI_GATEWAY_TOKEN",
    "RUNINFRA_GATEWAY_KEY",
    "SNOWFLAKE_ACCOUNT",
    "SNOWFLAKE_CORTEX_PAT",
    "SUBMODEL_INSTAGEN_ACCESS_KEY",
    "WATSONX_AI_APIKEY",
    "WATSONX_AI_PROJECT_ID",
    "ZENIFRA_AI_KEY",
    # read by the provider loaders, not listed in the catalogue
    "AWS_PROFILE",
    "AWS_SESSION_TOKEN",
    "AWS_DEFAULT_REGION",
    "GCP_PROJECT",
    "GCLOUD_PROJECT",
    "VERTEX_LOCATION",
    "AICORE_RESOURCE_GROUP",
    "AICORE_DEPLOYMENT_ID",
)
# #1241 (D3): proxies/CA (OpenCode 1.x honours HTTP(S)_PROXY, NO_PROXY and
# NODE_EXTRA_CA_CERTS; the last already passes by the NODE_ prefix).
_OPENCODE_ENV_EXTRAS: tuple[str, ...] = (*_OPENCODE_PROVIDER_ENV, *NETWORK_ENV_NAMES)
_OPENCODE_ENV_PREFIXES: tuple[str, ...] = ("OPENCODE_",)

_RESUME_RE = re.compile(
    r"(?im)^\s*`?opencode(?:\s+run)?\s+(?:--session|-s)\s+(?P<token>ses_[A-Za-z0-9]+)`?\s*$"
)


# #970: OpenCode v2 (npm ``@opencode/cli``, binary also named ``opencode``)
# routes ``run`` through a shared per-user background service unless
# ``--standalone`` is passed, and its ``run --format json`` schema is
# unverified. Under Untether that would run the agent outside our process
# control (environment, cwd, cancel, stall watchdog), so only the 1.x CLI
# (npm ``opencode-ai``) is supported until a v2 adapter is built.
_SUPPORTED_MAJOR = 1

# #1384: ``opencode run`` rejects every ``ask`` permission by itself (#969).
# The tool then fails with OpenCode's PermissionRejectedError text, and the
# permission and its patterns appear only in the stderr warning line.
_PERMISSION_REJECTED_PREFIX = (
    "The user rejected permission to use this specific tool call"
)
_PERMISSION_STDERR_RE = re.compile(
    r"permission requested: (?P<permission>\S+) \((?P<patterns>.*)\); auto-rejecting"
)
_VERSION_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")
_VERSION_PROBE_TIMEOUT_S = 10.0
_VERSION_CACHE: dict[tuple[str, float], str | None] = {}
UNSUPPORTED_VERSION_BLOCK = "unsupported_version"
OTHER_PROJECT_BLOCK = "session_other_project"


def parse_opencode_version(output: str) -> tuple[int, ...] | None:
    """``opencode --version`` output → ``(major, minor[, patch])``, or None."""
    match = _VERSION_RE.search(output or "")
    if match is None:
        return None
    return tuple(int(g) for g in match.groups() if g is not None)


def _probe_opencode_version(path: str) -> str | None:
    """Run ``<opencode> --version`` (no session, no model call). None on failure.

    Tests stub this (see ``tests/conftest.py``).
    """
    try:
        proc = subprocess.run(  # nosec B603 — fixed argv, no shell
            [path, "--version"],
            capture_output=True,
            text=True,
            timeout=_VERSION_PROBE_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return (proc.stdout or "").strip() or None


def opencode_cli_version(cmd: str) -> str | None:
    """#970: the installed OpenCode CLI's version string, or None if unknown.

    One ``--version`` probe per (binary path, mtime), so an upgrade or a
    switch between the 1.x and 2.x packages re-probes. Blocking: call it
    off the event loop.
    """
    path = shutil.which(cmd) or (cmd if os.path.isabs(cmd) else None)
    if path is None:
        return None
    try:
        real = os.path.realpath(path)
        key = (real, os.stat(real).st_mtime)
    except OSError:
        return None
    if key in _VERSION_CACHE:
        return _VERSION_CACHE[key]
    output = _probe_opencode_version(real)
    if output is None:
        # Not cached: a transient failure (e.g. a slow first start) re-probes.
        logger.warning("opencode.version.probe_failed", cli_path=real)
        return None
    parsed = parse_opencode_version(output)
    version = ".".join(str(n) for n in parsed) if parsed is not None else None
    _VERSION_CACHE[key] = version
    logger.info("opencode.version.probe", cli_path=real, version=version)
    return version


def unsupported_version_message(version: str) -> str:
    """#970: the Telegram-facing refusal for an unsupported OpenCode CLI."""
    return (
        f"🛑 OpenCode {version} isn't supported yet, so this run wasn't started. "
        "Untether drives the OpenCode 1.x CLI; OpenCode 2.x (`@opencode/cli`) "
        "runs prompts on a shared background service outside Untether's "
        "control. Install the 1.x CLI on this host:\n"
        "`npm uninstall -g @opencode/cli && npm install -g opencode-ai@1`"
    )


def _extract_event_type(raw: str) -> str | None:
    """Extract the ``type`` field from raw JSON for diagnostics.

    Used when msgspec raises DecodeError (unrecognised event type) to provide
    visible feedback instead of silently dropping the event.
    """
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            t = obj.get("type")
            if isinstance(t, str):
                return t
    except (json.JSONDecodeError, ValueError):
        pass
    return None


@dataclass(slots=True)
class OpenCodeStreamState:
    """State tracked during OpenCode JSONL streaming."""

    pending_actions: dict[str, Action] = field(default_factory=dict)
    last_text: str | None = None
    # #955: complete text parts keyed by ``part.id`` (insertion-ordered), so
    # separate parts are joined with a blank line instead of glued together.
    text_parts: dict[str, str] = field(default_factory=dict)
    last_tool_error: str | None = None
    note_seq: int = 0
    session_id: str | None = None
    emitted_started: bool = False
    saw_step_finish: bool = False
    # #1384: a tool call failed because ``opencode run`` auto-rejected its
    # permission; ``rejected_permission`` names it when stderr said which.
    permission_rejected: bool = False
    rejected_permission: str | None = None
    # #1518: the chat's ``/model`` override for this run, if any.
    model_override: str | None = None
    accumulated_cost: float = 0.0
    accumulated_tokens: dict[str, int] = field(default_factory=dict)


def _permission_rejected_completed(
    state: OpenCodeStreamState,
    *,
    resume: ResumeToken | None,
    usage: dict[str, Any] | None,
) -> CompletedEvent | None:
    """#1384: the run ended on an auto-rejected permission with no text, so
    say what happened instead of passing OpenCode's "The user rejected"
    wording off as the answer. None when that isn't the case."""
    if state.last_text or not state.permission_rejected:
        return None
    what = f" for {state.rejected_permission}" if state.rejected_permission else ""
    message = (
        f"OpenCode needed permission{what}, and `opencode run` rejects "
        "permission requests automatically, so that tool call did not run. "
        "To allow it, add a rule to the `permission` settings in the "
        "project's `opencode.json`."
    )
    logger.info(
        "opencode.permission.auto_rejected",
        session_id=state.session_id,
        permission=state.rejected_permission,
    )
    return CompletedEvent(
        engine=ENGINE,
        ok=False,
        answer=message,
        resume=resume,
        error=message,
        # #1439: the message names the fix; resending is rejected the same way.
        usage={**(usage or {}), ERROR_EXPLAINED_KEY: True},
    )


def _action_event(
    *,
    phase: Literal["started", "updated", "completed"],
    action: Action,
    ok: bool | None = None,
    message: str | None = None,
    level: Literal["debug", "info", "warning", "error"] | None = None,
) -> ActionEvent:
    return ActionEvent(
        engine=ENGINE,
        action=action,
        phase=phase,
        ok=ok,
        message=message,
        level=level,
    )


def _accumulate_step_cost(state: OpenCodeStreamState, part: dict[str, Any]) -> None:
    """Accumulate cost and token data from a step_finish event."""
    cost = part.get("cost")
    if isinstance(cost, (int, float)):
        state.accumulated_cost += float(cost)
    tokens = part.get("tokens")
    if isinstance(tokens, dict):
        for key in ("input", "output", "reasoning"):
            val = tokens.get(key)
            if isinstance(val, int):
                state.accumulated_tokens[key] = (
                    state.accumulated_tokens.get(key, 0) + val
                )
        cache = tokens.get("cache")
        if isinstance(cache, dict):
            for key in ("read", "write"):
                val = cache.get(key)
                if isinstance(val, int):
                    cache_key = f"cache_{key}"
                    state.accumulated_tokens[cache_key] = (
                        state.accumulated_tokens.get(cache_key, 0) + val
                    )


def _build_usage(state: OpenCodeStreamState) -> dict[str, Any] | None:
    """Build a usage dict from accumulated cost/token data."""
    if state.accumulated_cost <= 0 and not state.accumulated_tokens:
        return None
    usage: dict[str, Any] = {}
    if state.accumulated_cost > 0:
        usage["total_cost_usd"] = state.accumulated_cost
    if state.accumulated_tokens:
        usage["usage"] = {
            "input_tokens": state.accumulated_tokens.get("input", 0),
            "output_tokens": state.accumulated_tokens.get("output", 0),
        }
        reasoning = state.accumulated_tokens.get("reasoning", 0)
        if reasoning:
            usage["usage"]["reasoning_tokens"] = reasoning
        cache_read = state.accumulated_tokens.get("cache_read", 0)
        cache_write = state.accumulated_tokens.get("cache_write", 0)
        if cache_read or cache_write:
            usage["usage"]["cache_read_tokens"] = cache_read
            usage["usage"]["cache_write_tokens"] = cache_write
    return usage


def _tool_kind_and_title(
    tool_name: str, tool_input: dict[str, Any]
) -> tuple[ActionKind, str]:
    return tool_kind_and_title(
        tool_name,
        tool_input,
        path_keys=("file_path", "filePath"),
        task_kind="tool",
    )


def _normalize_tool_title(
    title: str,
    *,
    tool_input: dict[str, Any],
) -> str:
    if "`" in title:
        return title

    path = tool_input_path(tool_input, path_keys=("file_path", "filePath"))
    if isinstance(path, str) and path:
        rel_path = relativize_path(path)
        if title in (path, rel_path):
            return f"`{rel_path}`"

    return title


def _patch_changes(metadata: Any) -> list[dict[str, str]]:
    """#1520: ``apply_patch`` lists the files it touched natively in
    ``state.metadata.files`` (``filePath``, ``type`` add/update/move/delete,
    ``movePath`` for a move). Empty for any other tool or a failed patch."""
    files = metadata.get("files") if isinstance(metadata, dict) else None
    if not isinstance(files, list):
        return []
    changes: list[dict[str, str]] = []
    for entry in files:
        if not isinstance(entry, dict):
            continue
        path = entry.get("movePath") or entry.get("filePath")
        kind = entry.get("type")
        if isinstance(path, str) and path:
            changes.append(
                {"path": path, "kind": kind if isinstance(kind, str) else "update"}
            )
    return changes


def _extract_tool_action(part: dict[str, Any]) -> Action | None:
    """Extract an Action from an OpenCode tool_use part."""
    state = part.get("state") or {}

    call_id = part.get("callID")
    if not isinstance(call_id, str) or not call_id:
        call_id = part.get("id")
        if not isinstance(call_id, str) or not call_id:
            return None

    tool_name = part.get("tool") or "tool"
    tool_input = state.get("input") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}

    kind, title = _tool_kind_and_title(tool_name, tool_input)
    changes = _patch_changes(state.get("metadata")) if kind == "file_change" else []

    state_title = state.get("title")
    if changes:
        # #1520: the state title is "Success. Updated the following files: …".
        title = ", ".join(relativize_path(change["path"]) for change in changes)
    elif isinstance(state_title, str) and state_title:
        title = _normalize_tool_title(state_title, tool_input=tool_input)

    detail: dict[str, Any] = {
        "name": tool_name,
        "input": tool_input,
        "callID": call_id,
    }

    if changes:
        detail["changes"] = changes
    elif kind == "file_change":
        path = tool_input.get("file_path") or tool_input.get("filePath")
        if path:
            detail["changes"] = [{"path": path, "kind": "update"}]

    return Action(id=call_id, kind=kind, title=title, detail=detail)


def translate_opencode_event(
    event: opencode_schema.OpenCodeEvent,
    *,
    title: str,
    state: OpenCodeStreamState,
    meta: dict[str, Any] | None = None,
) -> list[UntetherEvent]:
    """Translate an OpenCode JSON event into Untether events."""
    session_id = event.sessionID

    if isinstance(session_id, str) and session_id and state.session_id is None:
        state.session_id = session_id
        logger.debug("opencode.session.extracted", session_id=session_id)

    match event:
        case opencode_schema.StepStart():
            if not state.emitted_started and state.session_id:
                state.emitted_started = True
                logger.info(
                    "opencode.session.started", session_id=state.session_id, title=title
                )
                return [
                    StartedEvent(
                        engine=ENGINE,
                        resume=ResumeToken(engine=ENGINE, value=state.session_id),
                        title=title,
                        meta=meta,
                    )
                ]
            return []

        case opencode_schema.ToolUse(part=part):
            part = part or {}
            tool_state = part.get("state") or {}
            status = tool_state.get("status")

            action = _extract_tool_action(part)
            if action is None:
                return []

            if status == "completed":
                output = tool_state.get("output")
                metadata = tool_state.get("metadata") or {}
                exit_code = metadata.get("exit")

                is_error = False
                if isinstance(exit_code, int) and exit_code != 0:
                    is_error = True

                detail = dict(action.detail)
                if output is not None:
                    detail["output_preview"] = (
                        str(output)[:500] if len(str(output)) > 500 else str(output)
                    )
                detail["exit_code"] = exit_code

                state.pending_actions.pop(action.id, None)

                return [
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
                ]
            if status == "error":
                error = tool_state.get("error")
                metadata = tool_state.get("metadata") or {}
                exit_code = metadata.get("exit")

                detail = dict(action.detail)
                if error is not None:
                    detail["error"] = error
                    state.last_tool_error = str(error)
                    if str(error).startswith(_PERMISSION_REJECTED_PREFIX):
                        state.permission_rejected = True
                detail["exit_code"] = exit_code

                state.pending_actions.pop(action.id, None)

                return [
                    _action_event(
                        phase="completed",
                        action=Action(
                            id=action.id,
                            kind=action.kind,
                            title=action.title,
                            detail=detail,
                        ),
                        ok=False,
                        message=str(error) if error is not None else None,
                    )
                ]
            else:
                state.pending_actions[action.id] = action
                return [_action_event(phase="started", action=action)]

        case opencode_schema.Text(part=part):
            part = part or {}
            text = part.get("text")
            if isinstance(text, str) and text:
                # #955: ``opencode run`` emits each text part once, complete
                # (``run.ts`` only emits when ``part.time.end`` is set), so
                # successive events are distinct parts, not deltas. A repeated
                # ``part.id`` replaces its earlier text; an id-less part is
                # always a new part.
                part_id = part.get("id")
                if not isinstance(part_id, str) or not part_id:
                    part_id = f"_anon{len(state.text_parts)}"
                state.text_parts[part_id] = text
                state.last_text = "\n\n".join(state.text_parts.values())
            return []

        case opencode_schema.StepFinish(part=part):
            part = part or {}
            reason = part.get("reason")
            state.saw_step_finish = True
            _accumulate_step_cost(state, part)

            if reason == "stop":
                resume = None
                if state.session_id:
                    resume = ResumeToken(engine=ENGINE, value=state.session_id)

                usage = _build_usage(state)
                rejected = _permission_rejected_completed(
                    state, resume=resume, usage=usage
                )
                if rejected is not None:
                    return [rejected]
                # When OpenCode handles errors internally (e.g. file not
                # found), it may complete normally with no Text events.
                # Fall back to the last tool error message.
                answer = state.last_text or state.last_tool_error or ""
                logger.info(
                    "opencode.completed",
                    session_id=state.session_id,
                    answer_len=len(answer),
                    cost=state.accumulated_cost,
                )
                return [
                    CompletedEvent(
                        engine=ENGINE,
                        ok=True,
                        answer=answer,
                        resume=resume,
                        usage=usage,
                    )
                ]
            return []

        case opencode_schema.Error(error=error_value, message=message_value):
            raw_message = message_value if message_value is not None else error_value

            message = raw_message
            if isinstance(message, dict):
                data = message.get("data")
                if isinstance(data, dict) and data.get("message"):
                    message = data.get("message")
                else:
                    message = (
                        message.get("message")
                        or message.get("name")
                        or "opencode error"
                    )
            elif message is None:
                message = "opencode error"

            resume = None
            if state.session_id:
                resume = ResumeToken(engine=ENGINE, value=state.session_id)

            logger.error(
                "opencode.error",
                session_id=state.session_id,
                error=str(message),
            )
            answer = state.last_text or str(message)
            usage = None
            # #1518: OpenCode 1.19 reports an unknown model as a bare
            # UnknownError ("Unexpected server error"); the provider's
            # ProviderModelNotFoundError only reaches its own log. The hint
            # goes in the answer so the card shows it as text, not in the
            # error's code block.
            # Only before the model has produced anything: a mid-run
            # UnknownError on a working model keeps the send-again hint.
            if (
                state.model_override
                and not state.last_text
                and not state.saw_step_finish
                and isinstance(raw_message, dict)
                and raw_message.get("name") == "UnknownError"
            ):
                answer += (
                    f"\n\nIf the model `{state.model_override}` is the cause, "
                    "check the id with `opencode models` on the host; "
                    "`/model clear` goes back to the default."
                )
                usage = {ERROR_EXPLAINED_KEY: True}
            return [
                CompletedEvent(
                    engine=ENGINE,
                    ok=False,
                    answer=answer,
                    resume=resume,
                    error=str(message),
                    usage=usage,
                )
            ]

        case _:
            logger.debug(
                "opencode.event.unrecognised",
                event_type=type(event).__name__,
            )
            return []


@dataclass(slots=True)
class OpenCodeRunner(ResumeTokenMixin, JsonlSubprocessRunner):
    """Runner for OpenCode CLI."""

    engine: EngineId = ENGINE
    resume_re: re.Pattern[str] = _RESUME_RE

    opencode_cmd: str = "opencode"
    model: str | None = None
    session_title: str = "opencode"
    logger = logger

    async def run_impl(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        # #970: refuse OpenCode 2.x before anything is spawned. The probe
        # is cached per binary and runs off the event loop.
        blocked = await self._unsupported_version_event(resume)
        if blocked is None:
            blocked = self._other_project_event(resume)
        if blocked is not None:
            yield blocked
            return
        # Explicit parent ref: zero-arg super() breaks in @dataclass(slots=True).
        async with contextlib.aclosing(
            JsonlSubprocessRunner.run_impl(self, prompt, resume)
        ) as events:
            async for evt in events:
                yield evt

    async def _unsupported_version_event(
        self, resume: ResumeToken | None
    ) -> UntetherEvent | None:
        version = await anyio.to_thread.run_sync(
            opencode_cli_version, self.opencode_cmd
        )
        parsed = parse_opencode_version(version) if version else None
        if parsed is None:
            # Fail open: a slow or odd ``--version`` must never block 1.x
            # users. A missing binary fails at spawn with the usual error.
            logger.warning(
                "opencode.version.unknown", cmd=self.opencode_cmd, version=version
            )
            return None
        if parsed[0] <= _SUPPORTED_MAJOR:
            return None
        logger.error(
            "opencode.version.unsupported",
            version=version,
            supported_major=_SUPPORTED_MAJOR,
        )
        return EventFactory(ENGINE).completed_error(
            error=unsupported_version_message(str(version)),
            resume=resume,
            # Never ran the engine: keep the chat's saved session (#838).
            usage={PRESPAWN_BLOCKED_KEY: UNSUPPORTED_VERSION_BLOCK},
        )

    def _other_project_event(self, resume: ResumeToken | None) -> UntetherEvent | None:
        """``opencode run`` in one folder with ``--session`` of another does the
        work there, but gets none of its events and never exits.

        shortcut: only for a session this Untether process ran (its record is
        in memory); OpenCode has no cheap way to ask for a session's folder."""
        if resume is None or resume.is_continue:
            return None
        ran_in = session_run_context(ENGINE, resume.value)
        here = get_run_context()
        if (
            ran_in is None
            or ran_in.project is None
            or ran_in.project == (here.project if here is not None else None)
        ):
            return None
        logger.info(
            "opencode.session.other_project",
            session_id=resume.value,
            session_project=ran_in.project,
        )
        return EventFactory(ENGINE).completed_error(
            error=(
                f"That session belongs to another project, /{ran_in.project}. To"
                f" carry it on, send /{ran_in.project} and the resume line in one"
                " message. To stay in this chat's project, send your message"
                " without the resume line (/new if it keeps happening)."
            ),
            resume=resume,
            usage={PRESPAWN_BLOCKED_KEY: OTHER_PROJECT_BLOCK},
        )

    def format_resume(self, token: ResumeToken) -> str:
        if token.engine != ENGINE:
            raise RuntimeError(f"resume token is for engine {token.engine!r}")
        return f"`opencode --session {token.value}`"

    def command(self) -> str:
        return self.opencode_cmd

    def build_args(
        self,
        prompt: str,
        resume: ResumeToken | None,
        *,
        state: Any,
    ) -> list[str]:
        run_options = get_run_options()
        args = ["run", "--format", "json"]
        if resume is not None:
            if resume.is_continue:
                args.append("--continue")
            else:
                # #1034: yargs (1.14.33) reads a dash-leading token after
                # --session / --model as another flag; validate and join.
                args.append(
                    engine_argv.joined(
                        "--session", engine_argv.check_resume(resume.value)
                    )
                )
        model = self.model
        if run_options is not None and run_options.model:
            model = run_options.model
        if model is not None and model != "":
            args.append(
                engine_argv.joined("--model", engine_argv.check_model(str(model)))
            )
        if run_options is not None and run_options.reasoning:
            # #1519: provider-specific effort (`run --variant`); not
            # `--thinking`, which only shows thinking blocks.
            args.append(
                engine_argv.joined(
                    "--variant", engine_argv.check_reasoning(run_options.reasoning)
                )
            )
        # #1781: the prompt goes on stdin (base ``stdin_payload``). Linux caps
        # one argument at 128 KiB, and OpenCode puts quotes around an argument
        # with spaces.
        return args

    def new_state(self, prompt: str, resume: ResumeToken | None) -> OpenCodeStreamState:
        run_options = get_run_options()
        return OpenCodeStreamState(
            model_override=run_options.model if run_options is not None else None
        )

    def env(self, *, state: Any) -> dict[str, str] | None:
        """#1241: the allowlisted env, not Untether's whole service env.
        OpenCode 1.x has no native env filter for its shell tool or MCP
        servers. Its login (auth.json) is found via HOME / XDG_DATA_HOME."""
        user_exact, user_prefix = load_env_extras()
        log_user_extensions_once(user_exact, user_prefix)
        api_keys = [k for k in os.environ if k.endswith("_API_KEY")]  # D1 suffix rule
        env = filtered_env(
            extra_allow=(*user_exact, *_OPENCODE_ENV_EXTRAS, *api_keys),
            extra_prefix=(*user_prefix, *_OPENCODE_ENV_PREFIXES),
        )
        log_dropped_once(ENGINE, os.environ, env)
        return env

    def start_run(
        self,
        prompt: str,
        resume: ResumeToken | None,
        *,
        state: OpenCodeStreamState,
    ) -> None:
        pass

    def on_stderr_line(self, line: str, *, state: Any, proc: Any) -> None:
        """#1384: remember which permission ``opencode run`` auto-rejected."""
        if not isinstance(state, OpenCodeStreamState):
            return
        match = _PERMISSION_STDERR_RE.search(line)
        if match is None:
            return
        permission = match.group("permission").replace("`", "")
        patterns = match.group("patterns").replace("`", "").strip()
        state.rejected_permission = (
            f"`{permission}` (`{patterns}`)" if patterns else f"`{permission}`"
        )

    def invalid_json_events(
        self,
        *,
        raw: str,
        line: str,
        state: OpenCodeStreamState,
    ) -> list[UntetherEvent]:
        message = "Skipped a line from opencode that Untether couldn't read"
        return [self.note_event(message, state=state, detail={"line": raw})]

    def translate(
        self,
        data: opencode_schema.OpenCodeEvent,
        *,
        state: OpenCodeStreamState,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
    ) -> list[UntetherEvent]:
        # Build meta from runner config (OpenCode JSONL doesn't include model info)
        meta: dict[str, Any] | None = None
        model = self.model
        run_options = get_run_options()
        if run_options is not None and run_options.model:
            model = run_options.model
        if model is not None:
            meta = {"model": str(model)}
        if run_options is not None and run_options.reasoning:
            meta = {**(meta or {}), "effort": run_options.reasoning}

        return translate_opencode_event(
            data,
            title=self.session_title,
            state=state,
            meta=meta,
        )

    def decode_jsonl(self, *, line: bytes) -> opencode_schema.OpenCodeEvent:
        return opencode_schema.decode_event(line)

    def decode_error_events(
        self,
        *,
        raw: str,
        line: str,
        error: Exception,
        state: OpenCodeStreamState,
    ) -> list[UntetherEvent]:
        if isinstance(error, msgspec.DecodeError):
            event_type = _extract_event_type(raw)
            if event_type:
                self.get_logger().warning(
                    "opencode.event.unsupported",
                    event_type=event_type,
                    tag=self.tag(),
                )
                return [
                    self.note_event(
                        # #1439: neutral wording; the type name is still shown.
                        "Skipped an OpenCode event this Untether doesn't"
                        f" know: {event_type}",
                        state=state,
                    )
                ]
            self.get_logger().warning(
                "jsonl.msgspec.invalid",
                tag=self.tag(),
                error=str(error),
                error_type=error.__class__.__name__,
            )
            return []
        # Explicit parent ref: zero-arg super() breaks in @dataclass(slots=True)
        # on Python <3.14 because the __class__ cell references the pre-slot class.
        return JsonlSubprocessRunner.decode_error_events(
            self,
            raw=raw,
            line=line,
            error=error,
            state=state,
        )

    def process_error_events(
        self,
        rc: int,
        *,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
        state: OpenCodeStreamState,
        stderr_lines: list[str] | None = None,
    ) -> list[UntetherEvent]:
        parts = [f"opencode failed ({_rc_label(rc)})."]
        session = _session_label(found_session, resume)
        if session:
            parts.append(f"session: {session}")
        excerpt = _stderr_excerpt(stderr_lines)
        if excerpt:
            parts.append(excerpt)
        message = "\n".join(parts)
        logger.error("opencode.process.failed", rc=rc, session_id=state.session_id)
        resume_for_completed = found_session or resume
        return [
            self.note_event(
                message,
                state=state,
                ok=False,
            ),
            CompletedEvent(
                engine=ENGINE,
                ok=False,
                answer=state.last_text or "",
                resume=resume_for_completed,
                error=message,
            ),
        ]

    def stream_end_events(
        self,
        *,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
        state: OpenCodeStreamState,
        stderr_lines: list[str] | None = None,
    ) -> list[UntetherEvent]:
        if not found_session:
            parts = ["opencode finished but no session_id was captured"]
            session = _session_label(None, resume)
            if session:
                parts.append(f"session: {session}")
            message = "\n".join(parts)
            logger.warning("opencode.stream.no_session")
            resume_for_completed = resume
            return [
                CompletedEvent(
                    engine=ENGINE,
                    ok=False,
                    answer=state.last_text or "",
                    resume=resume_for_completed,
                    error=message,
                )
            ]

        if state.saw_step_finish:
            usage = _build_usage(state)
            rejected = _permission_rejected_completed(
                state, resume=found_session, usage=usage
            )
            if rejected is not None:
                return [rejected]
            answer = state.last_text or state.last_tool_error or ""
            return [
                CompletedEvent(
                    engine=ENGINE,
                    ok=True,
                    answer=answer,
                    resume=found_session,
                    usage=usage,
                )
            ]

        parts = ["opencode finished without a result event"]
        session = _session_label(found_session, resume)
        if session:
            parts.append(f"session: {session}")
        message = "\n".join(parts)
        return [
            CompletedEvent(
                engine=ENGINE,
                ok=False,
                answer=state.last_text or "",
                resume=found_session,
                error=message,
            )
        ]


# --- model list (#512) -------------------------------------------------------

_MODELS_TIMEOUT_S = 20.0  # about 3 s on 1.19.6; its plugins load first
_MODELS_MAX_BYTES = 1_000_000
_MODELS_TTL_S = 300.0
_MODELS_FAILURE_TTL_S = 30.0
_MODELS_REFRESH_GAP_S = 15.0  # ↻ Refresh is open to non-admins; a read costs CPU
# A tap still counts on a list this old, so a page drawn just before the TTL
# ran out keeps working for a while.
_MODELS_TAP_MAX_AGE_S = 900.0


@dataclass(frozen=True, slots=True)
class OpenCodeModels:
    """One ``opencode models`` read. ``ids`` is empty when the read failed."""

    ids: tuple[str, ...]
    read_at: float  # time.monotonic()

    @property
    def fingerprint(self) -> str:
        """Ties a button's index to exactly this list, in this order."""
        return hashlib.sha256("\n".join(self.ids).encode()).hexdigest()[:8]


# Keyed by (command, folder): OpenCode's config can add providers per project.
_MODELS_CACHE: dict[tuple[str, str], OpenCodeModels] = {}
_MODELS_LOCKS: dict[tuple[str, str], anyio.Lock] = {}


def reset_models_cache() -> None:
    _MODELS_CACHE.clear()
    _MODELS_LOCKS.clear()


def parse_opencode_models(output: str) -> tuple[str, ...]:
    """``opencode models`` prints one ``provider/model`` per line. Anything
    else (plugin noise, colour codes, an id `/model set` would refuse) is
    dropped, so every id kept is printable and safe to pass as ``--model``."""
    ids: dict[str, None] = {}
    for raw in output.splitlines():
        line = raw.strip()
        provider, _, name = line.partition("/")
        if (
            provider
            and name
            and "\ufffd" not in line  # undecodable: not the real id
            and engine_argv.model_problem(line) is None
        ):
            ids[line] = None
    return tuple(ids)


async def _run_opencode_models(
    runner: OpenCodeRunner, cwd: Path | None
) -> tuple[str, ...]:
    """Run ``opencode models`` (no session, no model call) as a run is spawned:
    same command, filtered env, folder and guards. Empty on any failure."""
    if (
        await runner._unsupported_version_event(None) is not None
        or runner._check_prespawn_ram_guard(None) is not None
    ):
        return ()
    started = time.monotonic()
    out = bytearray()
    rc: int | None = None
    error: str | None = None
    try:
        with anyio.fail_after(_MODELS_TIMEOUT_S):
            async with manage_subprocess(
                [runner.command(), "models"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=apply_run_env(runner.env(state=None), None),
                cwd=cwd,
            ) as proc:
                assert proc.stdout is not None  # nosec B101 — PIPE above
                async for chunk in proc.stdout:
                    out += chunk
                    if len(out) > _MODELS_MAX_BYTES:
                        error = "too_large"
                        break
                else:
                    rc = await proc.wait()
    except TimeoutError:
        error = "timeout"
    except OSError as exc:
        error = type(exc).__name__
    ids: tuple[str, ...] = ()
    if error is None and rc == 0:
        ids = parse_opencode_models(out.decode("utf-8", errors="replace"))
    (logger.info if ids else logger.warning)(
        "opencode.models.read",
        elapsed_ms=int((time.monotonic() - started) * 1000),
        models=len(ids),
        rc=rc,
        error=error,
    )
    return ids


async def read_opencode_models(
    runner: OpenCodeRunner, cwd: Path | None, *, refresh: bool = False
) -> OpenCodeModels | None:
    """The models OpenCode offers in *cwd*, cached; None when it can't say.
    One spawn at a time per folder: callers that waited use its answer."""
    key = (runner.command(), str(cwd or ""))
    asked_at = time.monotonic()
    async with _MODELS_LOCKS.setdefault(key, anyio.Lock()):
        hit = _MODELS_CACHE.get(key)
        if hit is not None:
            ttl = _MODELS_TTL_S if hit.ids else _MODELS_FAILURE_TTL_S
            if refresh:
                ttl = _MODELS_REFRESH_GAP_S if hit.ids else 0.0
            if hit.read_at >= asked_at or time.monotonic() - hit.read_at < ttl:
                return hit if hit.ids else None
        ids = await _run_opencode_models(runner, cwd)
        hit = _MODELS_CACHE[key] = OpenCodeModels(ids, time.monotonic())
    return hit if hit.ids else None


def peek_opencode_models(
    runner: OpenCodeRunner, cwd: Path | None, *, max_age_s: float = _MODELS_TTL_S
) -> OpenCodeModels | None:
    """The cached list for *cwd* if younger than *max_age_s*; never spawns."""
    hit = _MODELS_CACHE.get((runner.command(), str(cwd or "")))
    if hit is None or not hit.ids or time.monotonic() - hit.read_at >= max_age_s:
        return None
    return hit


def picked_opencode_model(
    runner: OpenCodeRunner, cwd: Path | None, fingerprint: str, index: int
) -> str | None:
    """The model a picker button stands for, or None when its list is gone,
    too old or no longer the same."""
    models = peek_opencode_models(runner, cwd, max_age_s=_MODELS_TAP_MAX_AGE_S)
    if models is None or models.fingerprint != fingerprint:
        return None
    return models.ids[index] if index < len(models.ids) else None


def _read_opencode_default_model() -> str | None:
    """Read the default model from OpenCode's own config file.

    OpenCode stores its config at ``~/.config/opencode/opencode.json`` with a
    top-level ``"model"`` key (e.g. ``"openai/gpt-5.2"``).  We read this at
    runner construction time so the model appears in the Telegram footer even
    when no override is set in ``untether.toml``.
    """
    oc_config = Path.home() / ".config" / "opencode" / "opencode.json"
    try:
        data = json.loads(oc_config.read_text(encoding="utf-8"))
        model = data.get("model")
        if isinstance(model, str) and model:
            return model
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    return None


def build_runner(config: EngineConfig, config_path: Path) -> Runner:
    """Build an OpenCodeRunner from configuration."""
    opencode_cmd = "opencode"

    model = config.get("model")
    if model is not None and not isinstance(model, str):
        logger.warning(
            "opencode.config.invalid",
            error="model must be a string",
            config_path=str(config_path),
        )
        raise ConfigError(
            f"Invalid `opencode.model` in {config_path}; expected a string."
        )
    if model:
        problem = engine_argv.model_problem(model)
        if problem is not None:  # #1034
            raise ConfigError(
                f"Invalid `opencode.model` in {config_path}; a model id {problem}."
            )

    # Fall back to OpenCode's own config for the default model so it appears
    # in the Telegram footer even without an untether.toml override.
    if model is None:
        model = _read_opencode_default_model()
        if model is not None:
            logger.debug("opencode.default_model.detected", model=model)

    title = str(model) if model is not None else "opencode"

    return OpenCodeRunner(
        opencode_cmd=opencode_cmd,
        model=model,
        session_title=title,
    )


BACKEND = EngineBackend(
    id="opencode",
    build_runner=build_runner,
    install_cmd="npm install -g opencode-ai@1",
    # #417: tokens are per run; the ledger keeps the session total.
    usage_scope={"tokens": "per_run"},
)
