"""Codex ``app-server`` transport (#962) and its support gate (#961).

Detect, don't assume: before the first app-server spawn per installed binary,
Untether asks the CLI for its own protocol schema (``codex app-server
generate-json-schema``, stable and ``--experimental``; zero tokens, ~0.2 s
each) and checks every method it depends on is there at the expected tier
(``schemas/codex_app_server.py``). A CLI that fails the check is refused
before spawn; the version is only quoted in the message.

``CodexAppServerRunner`` (``[engines.codex] transport = "app-server"``) runs
one private ``codex app-server --listen stdio://`` per run over the
single-reader JSON-RPC peer in ``codex_rpc.py``.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import anyio
import msgspec

from .. import __version__, arrival_mode
from ..arrival_mode import plan_auto_overruled
from ..events import EventFactory
from ..interactive.questions import (
    _ASK_QUESTION_FLOWS,
    _PENDING_ASK_REQUESTS,
    AskQuestionState,
    format_question_message,
    get_question_option_buttons,
)
from ..interactive.registry import drop_session, register, snapshot, withdraw
from ..logging import get_logger
from ..markdown import format_duration
from ..model import (
    ActionEvent,
    ActionPhase,
    CompletedEvent,
    ResumeToken,
    StartedEvent,
    UntetherEvent,
)
from ..runner import (
    PRESPAWN_BLOCKED_KEY,
    RETIRED_CARDS_KEY,
    REVIEW_CARD_KEY,
    JsonlStreamState,
    JsonlSubprocessRunner,
)
from ..schemas import codex as codex_schema
from ..schemas import codex_app_server as cas
from ..schemas.codex_app_server import (
    CODEX_APP_SERVER_SENDS,
    CODEX_APP_SERVER_TYPES,
    CODEX_APP_SERVER_USED,
    MIN_TESTED_APP_SERVER_VERSION,
)
from ..utils.antigravity_argv import COMPACT_COMMAND, native_compact_prompt
from ..utils.antigravity_context import context_pct
from ..utils.env_policy import apply_run_env
from ..utils.error_display import redact_url_secrets
from ..utils.paths import get_run_base_dir, get_run_channel_id, relativize_path
from ..utils.streams import LineReader
from ..utils.subprocess import kill_process, terminate_process
from . import codex_approvals as approvals
from . import codex_reads
from .codex import (
    ENGINE,
    CodexRunner,
    CodexRunState,
    _AgentMessageSummary,
    _parse_reconnect_message,
    _select_final_answer,
    _translate_item_event,
    _warn_webhook_unknown_mode,
    _warning_display_text,
    _webhook_safe_trigger,
    codex_child_env,
    stricter_mode_now,
)
from .codex_rpc import (
    DECLINE_HANDLERS,
    DEFER,
    WRITE_TIMEOUT_S,
    CodexRpcClosed,
    CodexRpcPeer,
    CodexRpcWriteTimeout,
    Notification,
    Response,
    ServerRequest,
)
from .run_options import (
    CODEX_PLAN_MODES,
    get_run_options,
    permission_mode_source,
    steer_options_match,
)

logger = get_logger(__name__)

APP_SERVER_UNSUPPORTED_BLOCK = "codex_app_server_unsupported"
SCHEMA_BUNDLE_FILE = "codex_app_server_protocol.schemas.json"
_PROBE_TIMEOUT_S = 30.0
_UNIONS = {
    "client_request": "ClientRequest",
    "client_notification": "ClientNotification",
    "server_notification": "ServerNotification",
    "server_request": "ServerRequest",
}

type Bundle = dict[str, Any]
# key → (tier, {name: tier}); see ``schema_subset``.
type Subset = dict[str, dict[str, Any]]


# --- schema subset ----------------------------------------------------------


def _resolve(bundle: Bundle, ref: str) -> dict[str, Any] | None:
    node: Any = bundle
    for part in ref.removeprefix("#/").split("/"):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node if isinstance(node, dict) else None


def _definition(bundle: Bundle, name: str) -> dict[str, Any] | None:
    defs = bundle.get("definitions", {})
    found = defs.get(name)
    if found is None:
        found = defs.get("v2", {}).get(name)
    return found if isinstance(found, dict) else None


def _props(defn: dict[str, Any] | None) -> set[str]:
    return set((defn or {}).get("properties", {}))


def _string_values(defn: dict[str, Any] | None) -> set[str]:
    if defn is None:
        return set()
    values = {v for v in defn.get("enum", ()) if isinstance(v, str)}
    for variant in defn.get("oneOf", ()):
        values |= {v for v in variant.get("enum", ()) if isinstance(v, str)}
        # #963: an object variant (``{"acceptWithExecpolicyAmendment": …}``)
        # counts by its only required key.
        required = variant.get("required", ())
        if variant.get("type") == "object" and len(required) == 1:
            values.add(required[0])
    return values


def _flat_view(bundle: Bundle) -> dict[str, set[str]]:
    """One bundle as ``key → names`` for everything Untether depends on."""
    view: dict[str, set[str]] = {}
    for kind, union_name in _UNIONS.items():
        union = _definition(bundle, union_name) or {}
        for variant in union.get("oneOf", ()):
            props = variant.get("properties", {})
            methods = props.get("method", {}).get("enum", ())
            if len(methods) != 1 or (kind, methods[0]) not in CODEX_APP_SERVER_USED:
                continue
            names: set[str] = set()
            params_ref = props.get("params", {}).get("$ref")
            params = _resolve(bundle, params_ref) if params_ref else None
            names |= {f"params.{p}" for p in _props(params)}
            if kind.endswith("request") and params is not None:
                title = str(params.get("title", ""))
                response = _definition(
                    bundle, title.removesuffix("Params") + "Response"
                )
                names |= {f"result.{p}" for p in _props(response)}
            view[f"{kind} {methods[0]}"] = names
    for type_name, variants in CODEX_APP_SERVER_TYPES.items():
        defn = _definition(bundle, type_name)
        if defn is None:
            continue
        if not variants:
            view[f"type {type_name}"] = _props(defn)
            continue
        for variant in defn.get("oneOf", ()):
            tags = variant.get("properties", {}).get("type", {}).get("enum", ())
            if len(tags) == 1 and tags[0] in variants:
                view[f"type {type_name}.{tags[0]}"] = _props(variant)
    for enum_name in CODEX_APP_SERVER_SENDS:
        values = _string_values(_definition(bundle, enum_name))
        if values:
            view[f"enum {enum_name}"] = values
    return view


def schema_subset(stable: Bundle, experimental: Bundle) -> Subset:
    """The tiered subset of both bundles: ``{key: {"tier", "names"}}``.

    A key or name in the stable bundle is ``S``; one only in the experimental
    bundle is ``E``. This is what the committed fixture holds and what the
    drift test and the gate compare.
    """
    s_view, e_view = _flat_view(stable), _flat_view(experimental)
    subset: Subset = {}
    for key in sorted(s_view.keys() | e_view.keys()):
        s_names = s_view.get(key, set())
        names = s_names | e_view.get(key, set())
        subset[key] = {
            "tier": "S" if key in s_view else "E",
            "names": {n: ("S" if n in s_names else "E") for n in sorted(names)},
        }
    return subset


def unsupported_methods(subset: Subset) -> list[str]:
    """What blocks the transport: a used method missing, or one Untether
    uses as stable that is now experimental-only."""
    problems: list[str] = []
    for (kind, method), tier in CODEX_APP_SERVER_USED.items():
        found = subset.get(f"{kind} {method}")
        if found is None:
            problems.append(f"`{method}` missing")
        elif tier == "S" and found["tier"] != "S":
            problems.append(f"`{method}` is experimental-only")
    return problems


# --- probing the installed CLI ----------------------------------------------


def _run(
    argv: list[str], cwd: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # nosec B603 — fixed argv, no shell
        argv,
        capture_output=True,
        text=True,
        timeout=_PROBE_TIMEOUT_S,
        stdin=subprocess.DEVNULL,
        cwd=cwd,
        env=env,
        check=False,
    )


def generate_schema_bundle(cmd: str, out_dir: Path, *, experimental: bool) -> Bundle:
    """Run ``codex app-server generate-json-schema`` and load the bundle.

    Raises ``RuntimeError`` (rc != 0, no bundle) or ``OSError`` /
    ``subprocess.SubprocessError`` (could not run, timed out, killed, crashed).
    """
    argv = [cmd, "app-server", "generate-json-schema", "--out", str(out_dir)]
    if experimental:
        argv.insert(3, "--experimental")
    proc = _run(argv, str(out_dir.parent))
    bundle_path = out_dir / SCHEMA_BUNDLE_FILE
    if proc.returncode < 0 or proc.returncode > 128:  # a signal, or a shim's
        raise subprocess.CalledProcessError(proc.returncode, argv[0])
    if proc.returncode != 0 or not bundle_path.is_file():
        raise RuntimeError(f"generate-json-schema exited rc={proc.returncode}")
    return json.loads(bundle_path.read_text(encoding="utf-8"))


def probe_schema_subset(cmd: str) -> Subset:
    """Both bundles from the installed CLI → ``schema_subset`` (temp dir cleaned)."""
    with tempfile.TemporaryDirectory(prefix="untether-codex-schema-") as tmp:
        root = Path(tmp)
        stable = generate_schema_bundle(cmd, root / "stable", experimental=False)
        experimental = generate_schema_bundle(cmd, root / "exp", experimental=True)
    return schema_subset(stable, experimental)


@dataclass(frozen=True, slots=True)
class AppServerSupport:
    version: str | None
    problems: tuple[str, ...]
    # False: the check itself failed, so this says nothing about the CLI (#1866).
    probed: bool = True

    @property
    def ok(self) -> bool:
        return not self.problems


_SUPPORT_CACHE: dict[tuple[str, float], AppServerSupport] = {}


def _is_compact(prompt: str) -> bool:
    """#964: only a bare ``/compact`` (or ``/compact@bot``) is Codex's
    compaction; ``/compact <text>`` stays an ordinary prompt (D6)."""
    return native_compact_prompt(prompt) == COMPACT_COMMAND


def _cli_version(path: str) -> str | None:
    try:
        proc = _run([path, "--version"], tempfile.gettempdir())
    except (OSError, subprocess.SubprocessError):
        return None
    out = (proc.stdout or "").strip()
    return out.removeprefix("codex-cli ").strip() or None


def codex_app_server_support(cmd: str) -> AppServerSupport:
    """#961: can this Codex CLI run Untether's app-server transport?

    Cached per (binary path, mtime), so a Codex auto-update re-checks. A
    probe that could not run (timeout, OS error) is not cached. Blocking:
    call it off the event loop.
    """
    path = shutil.which(cmd) or (cmd if os.path.isabs(cmd) else None)
    if path is None:
        return AppServerSupport(None, (f"`{cmd}` not found on PATH",))
    try:
        real = os.path.realpath(path)
        key = (real, os.stat(real).st_mtime)
    except OSError as exc:
        return AppServerSupport(None, (f"cannot stat `{cmd}`: {exc.strerror}",))
    cached = _SUPPORT_CACHE.get(key)
    if cached is not None:
        return cached
    version = _cli_version(path)
    try:
        problems = tuple(unsupported_methods(probe_schema_subset(path)))
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(
            "codex.app_server.probe_failed", version=version, error=type(exc).__name__
        )
        return AppServerSupport(version, ("schema probe could not run",), probed=False)
    except (RuntimeError, ValueError) as exc:
        # Old CLI without the subcommand, or an unreadable bundle.
        problems = (f"schema unavailable ({exc})",)
    support = AppServerSupport(version, problems)
    _SUPPORT_CACHE[key] = support
    if support.ok:
        logger.info("codex.app_server.ready", version=version)
    else:
        logger.error(
            "codex.app_server.unsupported", version=version, problems=list(problems)
        )
    return support


_FEATURE_CACHE: dict[tuple[str, float], frozenset[str]] = {}


def knows_feature(cmd: str, name: str) -> bool:
    """#1882: does this Codex CLI list feature *name*? It refuses to start on
    ``-c features.<name>`` when it doesn't. Cached per (binary path, mtime);
    a probe that failed is not. Blocking: call it off the event loop."""
    path = shutil.which(cmd)
    if path is None:
        return False
    try:
        real = os.path.realpath(path)
        key = (real, os.stat(real).st_mtime)
        if key not in _FEATURE_CACHE:
            env = apply_run_env(codex_child_env(), None)
            proc = _run([path, "features", "list"], tempfile.gettempdir(), env)
            if proc.returncode != 0:
                raise subprocess.CalledProcessError(proc.returncode, path)
            _FEATURE_CACHE[key] = frozenset(
                line.split()[0] for line in proc.stdout.splitlines() if line.strip()
            )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        logger.warning("codex.features_probe_failed", error=type(exc).__name__)
        return False
    return name in _FEATURE_CACHE[key]


def unsupported_message(support: AppServerSupport) -> str:
    version = support.version or "unknown version"
    detail = "; ".join(support.problems[:3])
    return (
        f"🛑 This Codex CLI ({version}) doesn't provide the app-server protocol "
        f"Untether needs ({detail}), so this run wasn't started. The app-server "
        f"transport is tested with codex-cli {MIN_TESTED_APP_SERVER_VERSION} or "
        'later: upgrade Codex, or switch to `transport = "exec"` under `[engines.codex]`.'
    )


async def app_server_unsupported_event(
    cmd: str, resume: ResumeToken | None
) -> CompletedEvent | None:
    """The pre-spawn refusal for ``run_impl``, or None when supported."""
    support = await anyio.to_thread.run_sync(codex_app_server_support, cmd)
    if support.ok:
        return None
    return EventFactory("codex").completed_error(
        error=unsupported_message(support),
        resume=resume,
        # Never ran the engine: keep the chat's saved session (#838).
        usage={PRESPAWN_BLOCKED_KEY: APP_SERVER_UNSUPPORTED_BLOCK},
    )


# --- the transport (#962) ---------------------------------------------------

# Streams Untether never renders (it reads completed items, not deltas).
OPT_OUT_NOTIFICATIONS: tuple[str, ...] = (
    "item/agentMessage/delta",
    "item/plan/delta",
    "item/reasoning/summaryTextDelta",
    "item/reasoning/textDelta",
    "item/commandExecution/outputDelta",
    "item/fileChange/outputDelta",
)
# #965: an experimental connection (plan mode) also gets these; Untether
# reads neither (Δ D40, F19).
_EXPERIMENTAL_OPT_OUTS: tuple[str, ...] = (
    "turn/moderationMetadata",
    "thread/readState/changed",
)
# /continue: without sourceKinds the server lists only cli + vscode, which
# would miss exec-made threads. Sub-agent kinds stay out.
CONTINUE_SOURCE_KINDS: tuple[str, ...] = ("cli", "vscode", "exec", "appServer")
# The `sandbox` echo is a SandboxPolicy object; Untether sends SandboxMode.
_SANDBOX_POLICY_MODES = {
    "readOnly": "read-only",
    "workspaceWrite": "workspace-write",
    "dangerFullAccess": "danger-full-access",
    "externalSandbox": "danger-full-access",
}
_WRITABLE_SANDBOX_MODES = frozenset({"workspace-write", "danger-full-access"})
_EXIT_GRACE_S = 5.0
_STOPPED_INPUT = "codex app-server stopped accepting input"
_EXITED_EARLY = "codex app-server exited before the turn finished"
_UNTRUSTED_READ_ONLY_NOTE = (
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} This project isn't in Codex's"
    " trusted list, and a writable sandbox would make Codex trust it for this and"
    " future chats. Untether doesn't trust projects for you, so this run is"
    ' read-only. To allow writes, add `trust_level = "trusted"` under'
    ' `[projects."<repo root>"]` in `~/.codex/config.toml`.'
)
_UNTRUSTED_WORKTREE_NOTE = (
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} This run is in a worktree"
    " (`@branch`). Trust you gave the project itself doesn't count there, so this"
    ' run is read-only. To allow writes, add `trust_level = "trusted"` under'
    ' `[projects."<worktree folder>"]` in `~/.codex/config.toml`, or work in a'
    " trusted project without `@branch`."
)
_CONFIGURED_READ_ONLY_NOTE = (
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} Your Codex settings make this run"
    " read-only (`sandbox_mode`). To allow writes here, change it in"
    " `~/.codex/config.toml`."
)
# Its own row: progress rows are cut at 300 characters (#1675).
_UNTRUSTED_REVIEWER_NOTE = (
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} Codex's reviewer isn't used in a"
    " project you haven't trusted: a request to write outside the sandbox comes"
    " to you as an approval card."
)
_NO_EARLIER_SESSION_NOTE = (
    "No earlier Codex session in this project; started a new one."
)
_UNKNOWN_MODE_SAFE_WARNED: set[str] = set()
_INTERRUPT_BOUND_S = 3.0
_WARNING = "\N{WARNING SIGN}\N{VARIATION SELECTOR-16}"
# #1240 on app-server: the untrusted-project notice is a configWarning here,
# not exec's stderr line. Stable prefix only (codex-cli 0.170.0).
_UNTRUSTED_CONFIG_WARNING_PREFIX = (
    "Project-local config, hooks, and exec policies are disabled"
)
# Before the run has a thread nobody can be shown a card (never seen: Codex
# asks only mid-turn), so the peer's fail-closed decline stands.
# #1882: steered in when Codex asks and nobody can answer.
_NOBODY_ANSWERS = (
    "Nobody can answer questions in this run, so don't wait for a reply. Carry on"
    " with your best judgement, and say in your final answer what you asked and what"
    " you assumed. If a wrong guess could do harm that can't be undone, leave that"
    " step out and say so."
)
_QUESTION_HINT = "put the answer in this trigger's prompt, so Codex needn't ask"
_APPROVAL_DECLINED_NOTE = (
    f"{_WARNING} Codex asked for approval before the run started; declined"
)
_CHANGE_NOT_SHOWN_NOTE = (
    f"{_WARNING} Codex asked to edit files, but Untether couldn't show the"
    " change (it may be too large); declined"
)
_MAX_FILE_CHANGES = 32  # open fileChange items kept for their cards
_STOPPED_BY_CARD = (
    "\N{OCTAGONAL SIGN} Stopped: tell Codex what to do differently in your"
    " next message."
)
_WITHDRAWN = "\N{BLACK SQUARE FOR STOP}\N{VARIATION SELECTOR-16} Withdrawn by Codex"
_CANCELLED = "\N{BLACK SQUARE FOR STOP}\N{VARIATION SELECTOR-16} Cancelled"
# Items with no row: the prompt echo and hook text (plan: ``_item_rows``, #965).
_SILENT_ITEM_TYPES = frozenset({"userMessage", "hookPrompt"})
# #1448: ``subAgentActivity.kind`` → row wording (others shown as sent).
_SUBAGENT_ACTIVITY_VERBS = {"interacted": "messaged", "completed": "finished"}
# #832: Claude's 🗜️ wording (#819), so both engines read the same.
_COMPACTING_TITLE = "\N{COMPRESSION}\N{VARIATION SELECTOR-16} Compacting context…"
_COMPACTED_TITLE = "\N{COMPRESSION}\N{VARIATION SELECTOR-16} Context compacted"
# #964: a bare /compact with no saved Codex session (same pre-spawn key as
# Antigravity's #1114, so the bridge answers it as plain text).
NOTHING_TO_COMPACT_TEXT = (
    "Nothing to compact: this chat has no Codex session yet. "
    "Send a normal message to start one."
)
COMPACT_NO_CONVERSATION_BLOCK = "compact_no_conversation"
# #964: set by ``codex.build_runner`` when ``transport = "app-server"``; the
# steer target answers "not supported" on exec.
APP_SERVER_ACTIVE = False
# #964: how long a steer waits for Codex's answer (Codex answers in ms, P-S1).
STEER_RESPONSE_S = 5.0
# #964-3a: the same bound for a follow-up turn/start.
FOLLOWUP_RESPONSE_S = 5.0
# #1447: the bridge delivers a final while the reader is parked at its
# ``yield`` (two 60 s bounds), so nothing reads Codex's answers meanwhile. A
# follow-up waits up to this long for the reader before it writes.
READER_HOLD_S = 125.0
# #1450: set by ``codex.build_runner``: the extra_args a spawn uses now (None
# until built). A live session spawned with others is respawned.
SPAWN_EXTRA_ARGS: tuple[str, ...] | None = None
_TURN_EXITED = "codex app-server exited before the turn finished"
_SYSTEM_ERROR_NOTE = (
    "Codex reported a system error on this thread; the turn may not finish."
)
_CONTEXT_ACTION_ID = "codex.context"
# #965 D1: the lost-marker fallback (restart, /continue, a TUI-planned thread).
_PLAN_STUCK_NOTE = (
    f"{_WARNING} This Codex thread was still in Plan mode, so this turn planned"
    " instead of acting; send your message again"
)
_PLAN_STEP_MARKS = {"completed": "✓", "inProgress": "▸", "pending": "·"}
_UNKNOWN_ITEMS_LOGGED: set[str] = set()
# App-server names -> exec's, so exec's title helpers give the same rows.
_EXEC_STATUS = {"inProgress": "in_progress"}
_EXEC_WEB_ACTION = {"openPage": "open_page", "findInPage": "find_in_page"}


def codex_error_code(info: Any) -> str | None:
    """``TurnError.codexErrorInfo`` as one name: a string variant as is, an
    object variant (``{"httpConnectionFailed": {...}}``) by its only key."""
    if isinstance(info, str):
        return info or None
    if isinstance(info, dict) and len(info) == 1:
        key = next(iter(info))
        return key if isinstance(key, str) else None
    return None


def _exec_status(status: str) -> Any:
    return _EXEC_STATUS.get(status, status)


def _exec_item(item: cas.ThreadItem) -> codex_schema.ThreadItem | None:
    """The exec item an app-server item corresponds to, so exec's own
    translation renders it; None when exec has no such item."""
    match item:
        case cas.AgentMessageItem():
            return codex_schema.AgentMessageItem(
                id=item.id, text=item.text, phase=item.phase
            )
        case cas.CommandExecutionItem():
            return codex_schema.CommandExecutionItem(
                id=item.id,
                command=item.command,
                aggregated_output=item.aggregated_output or "",
                exit_code=item.exit_code,
                status=_exec_status(item.status),
            )
        case cas.FileChangeItem():
            # Each change's ``kind`` is ``{"type": "add"}`` here, ``"add"`` on exec.
            changes = [
                {**c, "kind": c["kind"].get("type")}
                if isinstance(c, dict) and isinstance(c.get("kind"), dict)
                else c
                for c in item.changes
            ]
            return codex_schema.FileChangeItem(
                id=item.id, changes=changes, status=_exec_status(item.status)
            )
        case cas.McpToolCallItem():
            result, error = item.result, item.error
            if isinstance(error, dict):
                error = error.get("message")
            return codex_schema.McpToolCallItem(
                id=item.id,
                server=item.server,
                tool=item.tool,
                arguments=item.arguments,
                result=codex_schema.McpToolCallItemResult(
                    content=result.get("content") or [],
                    structured_content=result.get("structuredContent"),
                )
                if isinstance(result, dict)
                else None,
                error=None
                if error is None
                else codex_schema.McpToolCallItemError(message=str(error)),
                status=_exec_status(item.status),
            )
        case cas.WebSearchItem():
            action = item.action
            if isinstance(action, dict) and action.get("type") in _EXEC_WEB_ACTION:
                action = {**action, "type": _EXEC_WEB_ACTION[action["type"]]}
            return codex_schema.WebSearchItem(
                id=item.id, query=item.query, action=action, results=item.results
            )
        case cas.ReasoningItem():
            text = "\n".join(s for s in item.summary if isinstance(s, str)).strip()
            return codex_schema.ReasoningItem(id=item.id, text=text)
    return None


def sandbox_policy_mode(policy: Any) -> str | None:
    """A ``SandboxPolicy`` echo (``{"type": "readOnly", …}``) as the
    kebab-case ``SandboxMode`` Untether sends; a string passes through."""
    if isinstance(policy, str):
        return policy
    if isinstance(policy, dict):
        return _SANDBOX_POLICY_MODES.get(policy.get("type"))  # type: ignore[arg-type]
    return None


def selected_project_entry(projects: Any, cwd: str, repo_root: str | None) -> Any:
    """The ``[projects]`` entry (from ``config/read``) Codex applies to *cwd*:
    the first key present, in ``ProjectTrustLookup::from_paths`` order
    (codex-cli 0.171.0): canonical cwd, cwd, canonical repo root, repo root.
    No parent walk, and a cwd entry shadows the root's even with no
    ``trust_level`` (#1408). config/read has no trust field, so Untether
    mirrors the lookup (gap register)."""
    if not isinstance(projects, dict) or not cwd:
        return None
    for path in (cwd, repo_root):
        if not path:
            continue
        for key in dict.fromkeys((str(Path(path).resolve()), path)):
            if key in projects:
                return projects[key]
    return None


def git_repo_root(cwd: Path) -> str | None:
    """*cwd*'s repo root as Codex finds it for trust (codex-cli 0.171.0
    ``git-utils/src/trust.rs`` ``resolve_root``): walk up from *cwd* to the
    first ``.git``; a ``.git`` directory without ``HEAD`` is skipped. Only a
    real ``.git`` directory with ``HEAD`` yields a root: a ``.git`` file
    (linked worktree, submodule, ``--separate-git-dir``) or any symlink fails
    closed (#1408; worktrees: #1413). No ``git`` call, so no hang and no
    divergence from Codex's filesystem walk."""
    base = cwd if cwd.is_dir() else cwd.parent
    for candidate in (base, *base.parents):
        dot_git = candidate / ".git"
        if not os.path.lexists(dot_git):
            continue
        if dot_git.is_symlink() or not dot_git.is_dir():
            return None
        head = dot_git / "HEAD"
        if head.is_symlink():
            return None
        if os.path.lexists(head):
            return str(candidate)
    return None


def _git_metadata(path: Path) -> str | None:
    """A small file of git's own: a real one, or None."""
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 64 * 1024:
        return None
    return os.fsdecode(path.read_bytes().strip()) or None


def _gitdir_target(dot_git: Path) -> Path | None:
    text = _git_metadata(dot_git)
    target = text.removeprefix("gitdir:").strip() if text else ""
    if not target or not (text or "").startswith("gitdir:"):
        return None
    return dot_git.parent / target


def linked_worktree_root(cwd: Path) -> str | None:
    """The main checkout Codex takes a linked worktree's trust from, with its
    checks (codex-cli 0.179.0 ``trust.rs``): the worktree's git dir is a real
    one under ``<common>/worktrees``, points back at this checkout, and the
    main checkout owns the common dir. Exec only (#1866): there a fresh branch
    run gets that trust from Codex itself; app-server fails closed (#1413)."""
    base = cwd if cwd.is_dir() else cwd.parent
    try:
        for checkout in (base, *base.parents):
            dot_git = checkout / ".git"
            if dot_git.is_file() or (dot_git / "HEAD").exists():
                break
        else:
            return None
        git_dir = _gitdir_target(dot_git)
        if git_dir is None or git_dir.is_symlink() or not git_dir.is_dir():
            return None
        real = git_dir.resolve(strict=True)
        back, link = _git_metadata(real / "gitdir"), _git_metadata(real / "commondir")
        if real.parent.name != "worktrees" or back is None or link is None:
            return None
        common = real.parent.parent
        registered = real / back
        main_root = git_dir.parent.parent.parent
        main_git: Path | None = main_root / ".git"
        if main_git is not None and not main_git.is_dir():
            main_git = _gitdir_target(main_git)
        if (
            registered.name != ".git"
            or registered.parent.resolve(strict=True) != checkout.resolve(strict=True)
            or (real / link).resolve(strict=True) != common
            or main_git is None
            or main_git.resolve(strict=True) != common
        ):
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    return str(main_root)


@dataclass(frozen=True, slots=True)
class Tier:
    """One Codex permission tier (#421) as ``thread/start`` fields.
    ``sandbox`` None = Codex's own setting (Full auto). A writable sandbox
    (or None) is sent only where ``config/read`` lists the project (DEC-7, D1)."""

    approval_policy: str
    sandbox: str | None
    reviewer: str = "user"
    # Footer label; None for Full auto (the default shows none).
    label: str | None = None


# #421 / #963 (DEC-5 labels): mode → tier. Unknown modes run as Safe (DEC-5).
TIERS: dict[str, Tier] = {
    "auto": Tier("never", None),
    "safe": Tier("never", "read-only", label="safe"),
    "ask": Tier("on-request", "workspace-write", label="ask me"),
    "ask-writes": Tier("on-request", "read-only", label="ask before writes"),
    "review": Tier("on-request", "workspace-write", "auto_review", "auto-review"),
    # #965 D3: plan turns run the Ask before writes triple.
    "plan": Tier("on-request", "read-only", label="plan first"),
    "plan-auto": Tier("on-request", "read-only", label="plan first (auto)"),
}


def _tier(mode: str | None, *, unattended: bool) -> Tier:
    tier = TIERS.get("auto" if mode is None else mode)
    if tier is None:
        _warn_unknown_mode_safe(str(mode))  # DEC-5: fail closed
        tier = TIERS["safe"]
    if unattended and tier.approval_policy != "never":
        # #835 / D4: nobody can answer; Codex asks nothing and actions that
        # need approval fail inside the sandbox.
        tier = Tier("never", tier.sandbox, "user", tier.label)
    return tier


def _warn_unknown_mode_safe(mode: str) -> None:
    if mode in _UNKNOWN_MODE_SAFE_WARNED:
        return
    _UNKNOWN_MODE_SAFE_WARNED.add(mode)
    logger.warning(
        "codex.app_server.unknown_mode_safe",
        mode=mode,
        note="unknown Codex permission_mode runs read-only on app-server (DEC-5)",
    )


def _run_model() -> str | None:
    """The chat's /model override (or a trigger's model), if any."""
    run_options = get_run_options()
    if run_options is not None and run_options.model:
        return str(run_options.model)
    return None


def _config_str(result: Any, key: str) -> str | None:
    """``config.<key>`` from a config/read result, if it is a non-empty string."""
    config = result.get("config") if isinstance(result, dict) else None
    value = config.get(key) if isinstance(config, dict) else None
    return value if isinstance(value, str) and value else None


def _config_model(result: Any) -> str | None:
    """``config.model`` from a config/read result (#1369).

    shortcut: with no model in Codex's config a resumed thread stays on its
    saved model (the modelNotFound hint says /new); model/list's
    ``isDefault`` would cover it at one more request."""
    return _config_str(result, "model")


@dataclass(slots=True)
class AppServerRunState(CodexRunState):
    prompt: str = ""
    cwd: str = ""
    # #421: the run's tier; ``sandbox`` is what thread/start|resume sends
    # (None = Codex's own setting), read-only where trust would be saved.
    tier: Tier = field(default_factory=lambda: TIERS["safe"])
    sandbox: str | None = None
    # Writable tiers: config/read decides whether that sandbox is safe to send.
    check_trust: bool = False
    # #1408: the cwd's git repo root as Codex's trust lookup sees it.
    repo_root: str | None = None
    # #1369: Codex's configured model (config/read), sent on a resume with no
    # /model override, since a resumed thread otherwise keeps its saved model.
    config_model: str | None = None
    # #1790: Codex's configured reasoning level (config/read), for the reset.
    config_effort: str | None = None
    proc: Any = None
    peer: CodexRpcPeer | None = None
    reader: LineReader | None = None
    # The message the current line decoded to (read by translate()).
    inbound: Response | Notification | None = None
    # Writes translate() asks for: (kind, method, params), flushed after it.
    outbox: list[tuple[str, str, dict[str, Any] | None]] = field(default_factory=list)
    pending_rows: list[UntetherEvent] = field(default_factory=list)
    thread_id: str | None = None
    turn_id: str | None = None
    # Set when a write failed: the run ends with this error.
    stopped: str | None = None
    seen_unknown: set[str] = field(default_factory=set)
    # item id -> (kind, title) of rows started but not completed (§0.5 rule 4).
    open_items: dict[str, tuple[str, str]] = field(default_factory=dict)
    retry_seen: bool = False
    moderation_logged: bool = False
    server_requests: int = 0
    model: str | None = None
    # #832: the latest thread/tokenUsage/updated. ``tokens`` is its
    # thread-cumulative ``total`` (exec's footer meaning, PLAN Q3);
    # ``context`` is (pct, used, window) from ``last``.
    tokens: cas.TokenUsageBreakdown | None = None
    # #1792: ``tokens`` moved since the last completed event reported it.
    tokens_unreported: bool = False
    context: tuple[int, int, int] | None = None
    ctx_emitted: tuple[int, int] | None = None
    compactions: int = 0
    # #964: a bare /compact run (thread/compact/start in place of turn/start).
    manual_compact: bool = False
    # #963: open approval cards (set once the thread is known; attended runs
    # only), fileChange items by id for their diff (cached before the
    # sub-agent filter), the chat's Diff preview, and an unattended run's
    # trigger + declined request kinds (#835 posture).
    cards: approvals.CodexApprovals | None = None
    file_changes: dict[str, list[Any]] = field(default_factory=dict)
    diff_preview: bool | None = None
    # #965: the chat's Ask mode (None = on); off answers questions empty.
    ask_questions: bool | None = None
    unattended: str | None = None
    unattended_denied: list[str] = field(default_factory=list)
    # A card's Stop (``cancel``) interrupted the turn on purpose.
    card_stop: bool = False
    # #1689: the turn Untether interrupted (/cancel, /new, time limit); its
    # unanswered cards read "Cancelled", not "Withdrawn by Codex".
    interrupted_turn: str | None = None
    # #1980: the goal's status as Codex last reported it (``thread/goal/updated``,
    # at a resume too); None: no goal. ``goal_refused``: it wasn't paused.
    goal_status: str | None = None
    goal_refused: bool = False
    # #1981: Untether wants it paused by itself (``goal_mode``: for that mode; None:
    # after Stop on a card), and the chat is told once Codex has answered.
    goal_asked: bool = False
    goal_notice: str | None = None
    # The goal's turn that began after that: (its id, that mode).
    goal_stopped_turn: tuple[str, str | None] | None = None
    # Whether the open turn began after it, in case it is the goal's: (the mode,).
    goal_turn_late: tuple[str | None] | None = None
    # #1412: the main thread's turn/completed arrived (any status); mirrored
    # onto ``JsonlStreamState.saw_result`` for session.summary.
    saw_result: bool = False
    # #964 steer: waiters by request id, and the text of each steer sent but
    # not yet seen as a userMessage (by its clientUserMessageId).
    steer_waits: dict[int, _SteerWait] = field(default_factory=dict)
    steer_texts: dict[str, str] = field(default_factory=dict)
    # #1876: the answers to this turn's closed questions, one of which Codex
    # read (steer id -> whether it came from the card).
    answer_steers: dict[str, bool] = field(default_factory=dict)
    # #1876: the ``not_run`` notice for steers the turn that ended never read.
    unread_steers: dict[str, list[str]] | None = None
    # #1911: steers Codex hadn't answered when their turn ended; it can still
    # accept them. (Whoever answered a question's card is told by the tap.)
    late_steers: set[str] = field(default_factory=set)
    # #1874: the turn ended before Codex read all that was sent into it.
    ended_unread: bool = False
    # #1412 item 1: thread/status/changed activeFlags per thread (sub-agent
    # threads too), set while ``active``.
    waiting: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # #964-3a turn state machine (plan §16 items 2-5), on top of the base
    # state's ``live_mode`` (964-3b decides when), ``turn_open`` and
    # ``completed_turns``.
    turn_reason: str = "unknown"
    turn_command_uuid: str | None = None
    # The follow-up turn/start in flight (one at a time), and the request id
    # of every follow-up start not yet answered: a late answer to one whose
    # waiter was dropped is recognised and ignored (review H1).
    pending_start: _StartWait | None = None
    followup_rids: set[int] = field(default_factory=set)
    # Set when the run ends; the thread stays owned until the process exits.
    closing: bool = False
    # ``clock.sleep`` items by id → monotonic deadline; duck-typed by the
    # bridge's stall monitor as an expected wait (``_has_pending_wakeup``)
    # and its countdown.
    live_wakeups: dict[str, float] = field(default_factory=dict)
    # #964-3b live session (the registry entry is this state, keyed by thread
    # in ``_RUNS_BY_THREAD``). ``lock`` serialises a follow-up write against
    # a close; ``spawn_options`` / ``spawn_cwd`` are compared by the bridge's
    # follow-up path (#996); ``live_close_reason`` / ``live_exit_cause`` are
    # duck-typed by the bridge. Idle grace and cap: ``[watchdog]``
    # ``post_result_limbo_grace`` / ``live_session_max_s`` (D11).
    lock: anyio.Lock = field(default_factory=anyio.Lock)
    spawn_options: Any = None
    spawn_cwd: Path | None = None
    extra_args: tuple[str, ...] = ()  # #1450: the spawn's
    # #1447: since when the reader is parked at its ``yield`` (None: reading).
    held_since: float | None = None
    spawned_at: float = field(default_factory=time.monotonic)
    idle_grace_s: float = 60.0
    live_max_s: float = 14400.0
    idle_since: float | None = None
    closed_at: float | None = None
    abs_cap_deferred: bool = False
    steer_closed: bool = False
    live_close_reason: str | None = None
    live_exit_cause: str | None = None
    # A compact follow-up's turn (``thread/compact/start``) is open.
    turn_compact: bool = False
    # §16 item 6: the trust Codex applied at spawn (``_trust_view``; writable
    # tiers only), re-read before each follow-up, and the waiters of those
    # re-reads by request id (kept until answered: a late answer is dropped).
    spawn_trust: tuple[Any, ...] | None = None
    read_waits: dict[int, _ReadWait] = field(default_factory=dict)
    listeners: list[Any] = field(default_factory=list)
    # #965: a plan-mode run (``plan`` / ``plan-auto``); ``experimental`` is the
    # connection's ``experimentalApi`` (plan mode or a D1 reset, fixed at
    # spawn); ``reset`` = the first turn sends ``collaborationMode default``;
    # ``plan_text`` = this turn's completed ``plan`` item.
    plan: bool = False
    experimental: bool = False
    reset: bool = False
    plan_text: str | None = None
    # #1688: this turn's ``request_user_input_async`` messages (text and
    # questions) Codex hasn't read an answer to; the answer is a user message.
    async_questions: list[cas.AgentMessageItem] = field(default_factory=list)
    # The chat's effort at spawn (a live follow-up has no run options).
    effort: str | None = None
    # 965-2 plan card: ``plan-auto`` approves by itself; ``approved_plan`` =
    # the approved plan's name (this run is its "Implement the plan.");
    # ``superseded_cards`` = older cards to retire; ``plan_hint`` = the 🔒
    # remedy for an unattended plan run.
    plan_auto: bool = False
    approved_plan: str | None = None
    superseded_cards: list[str] = field(default_factory=list)
    plan_hint: str | None = None
    # #1912: this run marked its thread as planning; Codex hasn't said so.
    plan_unconfirmed: bool = False

    # Duck-typed by the stall watchdogs (``runner._approval_pending``, the
    # bridge's ``_has_pending_approval``): Codex is waiting on the user. It
    # sets no flag for a question of its async tool (#1928).
    def awaiting_user_approval(self) -> bool:
        return bool(self.waiting) or self.oldest_question_wait() is not None

    def oldest_question_wait(self) -> float | None:
        """#1928: for the bridge's 10-minute reminder. Questions only: with
        every request (``control_request_snapshot``) the bridge would also
        re-post an approval whose card it can't see, without its command."""
        open_now = snapshot(self.cards.session_key) if self.cards else []
        return max((s.age_s for s in open_now if s.kind == "ask"), default=None)

    # Duck-typed by the bridge for a cancelled run (#1792).
    def unreported_usage(self) -> dict[str, int] | None:
        """The thread's total, if no completed event has carried it yet."""
        if self.tokens is None or not self.tokens_unreported:
            return None
        return {f: getattr(self.tokens, f) for f in codex_schema.CODEX_USAGE_FIELDS}


@dataclass(slots=True)
class _SteerWait:
    """One ``turn/steer`` (§16 item 1): unsent, sent and unconfirmed, or
    answered (``accepted`` / ``error``)."""

    command_uuid: str
    sent: bool = False
    accepted: bool = False
    error: str | None = None
    done: anyio.Event = field(default_factory=anyio.Event)


@dataclass(slots=True)
class _StartWait:
    """One follow-up ``turn/start`` (§16 item 2). ``rid`` is set before the
    write; ``turn_id`` by its response or an earlier ``turn/started``."""

    command_uuid: str
    text: str
    rid: int | None = None
    turn_id: str | None = None
    sent: bool = False
    accepted: bool = False
    absorbed: bool = False
    timed_out: bool = False
    # Its turn/started has been seen (attributed).
    started: bool = False
    error: str | None = None
    done: anyio.Event = field(default_factory=anyio.Event)
    # #964-3b: ``thread/compact/start`` (its answer is ``{}``, no turn id).
    compact: bool = False
    # When it was registered: a start whose turn never comes expires.
    at: float = field(default_factory=time.monotonic)


@dataclass(slots=True)
class _ReadWait:
    """A ``config/read`` sent from outside the reader (§16 item 6)."""

    result: Any = None
    error: str | None = None
    done: anyio.Event = field(default_factory=anyio.Event)


def _trust_view(cwd: str, result: Any) -> tuple[Any, ...]:
    """What the spawn's sandbox decision rests on, from a ``config/read``
    result: the ``trust_level`` of the ``[projects]`` entry Codex selects for
    ``cwd`` (#1408 lookup and repo root), its ``sandbox_mode`` and model."""
    config = result.get("config") if isinstance(result, dict) else None
    config = config if isinstance(config, dict) else {}
    entry = selected_project_entry(
        config.get("projects"), cwd, git_repo_root(Path(cwd))
    )
    level = entry.get("trust_level") if isinstance(entry, dict) else None
    return (level, config.get("sandbox_mode"), _config_model(result))


def _settle_start(state: AppServerRunState, wait: _StartWait) -> None:
    """Drop the in-flight start once nothing more can attribute to it:
    refused or absorbed, or accepted / timed out with its turn started. An
    accepted start whose turn hasn't started stays, so its turn/started (the
    answer can come first) is still the follow-up's."""
    if state.pending_start is not wait:
        return
    if (
        wait.error is not None
        or wait.absorbed
        or (wait.started and (wait.accepted or wait.timed_out))
    ):
        state.pending_start = None


# #965 D1: threads Untether saw in Plan mode (the mode is saved on the
# thread, P7). The next non-plan run opens an experimental connection and
# sends ``collaborationMode default`` once. In memory: a lost marker is
# caught by the resume echo (``_PLAN_STUCK_NOTE``).
_PLAN_THREADS: set[str] = set()


# Paired bold, or a code span (kept as is). ``**`` next to a ``/``, or opening
# inside a word (``2**8``), is a glob or an operator, not a marker (#1808).
_PLAN_BOLD_RE = re.compile(
    r"((`+)(?!`).*?(?<!`)\2(?!`))|(?<![\w/])\*\*(?=[^\s/])((?:`[^`]*`|[^`])+?)(?<=[^\s/])\*\*(?!/)",
    re.ASCII,
)


def _plan_name(text: str) -> str:
    """The card's title: the plan's first non-empty line, ≤60 chars."""
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    # Before the bullet, which would take the opening ``**``. Cut first: the
    # scan is quadratic, and only 60 characters are shown.
    line = _PLAN_BOLD_RE.sub(r"\1\3", line[:500])
    # Markdown off: a heading/bullet marker and backticks (a cut code span
    # garbles the card, live CX-34).
    line = (
        re.sub(r"^(?:(?!\*\*/)[#>*+-]+|\d+[.)])\s*", "", line).replace("`", "").strip()
    )
    line = line or "plan"
    return line if len(line) <= 60 else line[:59].rstrip() + "…"


def _needs_mode_reset(state: AppServerRunState) -> bool:
    """A stable process can't switch its plan-touched thread back to default
    (D1): a live follow-up must respawn instead of reusing it."""
    return not state.experimental and state.thread_id in _PLAN_THREADS


def _respawn_needed(state: AppServerRunState) -> bool:
    """A live follow-up can't go into this process: its thread is stuck in
    Plan mode (D1), or ``extra_args`` changed since spawn (#1450)."""
    return _needs_mode_reset(state) or (
        SPAWN_EXTRA_ARGS is not None and state.extra_args != SPAWN_EXTRA_ARGS
    )


def _reader_held(state: AppServerRunState) -> bool:
    """#1447: the bridge holds the reader (bounded), so an answer to a
    follow-up's ``config/read`` or ``turn/start`` would go unread."""
    return (
        state.held_since is not None
        and time.monotonic() - state.held_since < READER_HOLD_S
    )


def _collab_mode(state: AppServerRunState, mode: str) -> dict[str, Any]:
    """``turn/start.collaborationMode`` (experimental). ``settings.model``
    is required; the effort goes here because the field takes precedence
    over ``turn/start.effort``; ``developer_instructions: None`` = Codex's
    own template for the mode."""
    effort = state.effort
    if effort is None and mode == "default":
        # #1790: it outranks the config too, so null would run (and leave) the
        # thread on the model's default. Null is right for a plan turn.
        effort = state.config_effort
    return {
        "mode": mode,
        "settings": {
            "model": state.model,
            "reasoning_effort": effort,
            "developer_instructions": None,
        },
    }


# #964: the run that owns each thread right now. Set when the thread opens;
# released only once the run's process has exited (§16 item 4), and only by
# the run that still owns it.
_RUNS_BY_THREAD: dict[str, AppServerRunState] = {}


def _release_thread(state: AppServerRunState) -> None:
    if state.thread_id and _RUNS_BY_THREAD.get(state.thread_id) is state:
        del _RUNS_BY_THREAD[state.thread_id]


class CodexAppServerRunner(CodexRunner):
    """``codex app-server`` per run. Keeps the base ``run_impl`` (guards,
    watchdog, stderr, exit handling); overrides only the stdin and stdout
    seams so the process stays open for JSON-RPC."""

    process_label = "codex app-server"
    transport = "app-server"
    # #1412 item 1: the watchdogs read ``awaiting_user_approval``.
    _EXPOSE_ENGINE_STATE = True
    # #964: this runner may keep a run's process after its first turn (a
    # live session). ``codex.build_runner`` turns it on for the app-server
    # transport; each run then decides (``build_args``: ``[watchdog]
    # live_sessions``, attended runs only).
    keep_live = False
    # Instance-tunable for tests.
    exit_grace_s = _EXIT_GRACE_S
    write_timeout_s = WRITE_TIMEOUT_S
    interrupt_bound_s = _INTERRUPT_BOUND_S
    # #964-3b lifecycle: how often a live run checks its timers, and how long
    # past ``live_session_max_s`` a running turn may finish (#887's grace).
    live_poll_s = 1.0
    abs_cap_turn_grace_s = 1800.0

    async def run_impl(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        if resume is None and _is_compact(prompt):
            # #964: no thread, nothing to compact; never an empty run or probe.
            logger.info("codex.app_server.compact_no_conversation")
            yield EventFactory(ENGINE).completed_error(
                error=NOTHING_TO_COMPACT_TEXT,
                resume=None,
                usage={PRESPAWN_BLOCKED_KEY: COMPACT_NO_CONVERSATION_BLOCK},
            )
            return
        # #961: refuse a CLI without the protocol before anything spawns.
        refusal = await app_server_unsupported_event(self.codex_cmd, resume)
        if refusal is not None:
            yield refusal
            return
        async with contextlib.aclosing(
            JsonlSubprocessRunner.run_impl(self, prompt, resume)
        ) as events:
            async for evt in events:
                yield evt

    def permission_mode_label(self) -> str | None:
        """#1529: the footer's mode label before the thread opens (bridge seed)."""
        return _tier(self._permission_mode(), unattended=False).label

    def new_state(self, prompt: str, resume: ResumeToken | None) -> AppServerRunState:
        return AppServerRunState(
            factory=EventFactory(ENGINE),
            prompt=prompt,
            manual_compact=resume is not None and _is_compact(prompt),
        )

    def build_args(
        self, prompt: str, resume: ResumeToken | None, *, state: Any
    ) -> list[str]:
        run_options = get_run_options()
        raw_mode = run_options.permission_mode if run_options is not None else None
        webhook = _webhook_safe_trigger(run_options)
        if webhook is not None and raw_mode is not None:
            _warn_webhook_unknown_mode(webhook, raw_mode)
        state.unattended = run_options.unattended_trigger if run_options else None
        state.diff_preview = run_options.diff_preview if run_options else None
        state.ask_questions = run_options.ask_questions if run_options else None
        mode = self._permission_mode()
        state.tier = _tier(mode, unattended=bool(state.unattended))
        # #965: experimental only for plan mode, or once to reset a thread
        # Untether saw in plan mode (D1). Fixed here: it is per connection.
        state.plan = mode in CODEX_PLAN_MODES
        state.reset = (
            not state.plan
            and resume is not None
            and not resume.is_continue
            and resume.value in _PLAN_THREADS
        )
        state.experimental = state.plan or state.reset
        state.effort = (run_options.reasoning if run_options else None) or None
        self._plan_card_bookkeeping(state, mode, prompt, resume, run_options)
        state.sandbox = state.tier.sandbox
        state.check_trust = state.sandbox != "read-only"
        state.cwd = str(get_run_base_dir() or Path.cwd())
        # #964-3b: only an attended run on a live-capable runner goes live
        # (D5: a cron/webhook run's ``never`` policy must not take a chat
        # follow-up); ``[watchdog] live_sessions = false`` keeps per-run (D1).
        enabled, state.idle_grace_s, state.live_max_s = _live_settings()
        state.live_mode = self.keep_live and enabled and state.unattended is None
        state.spawn_cwd = get_run_base_dir()  # #996, #1733
        state.spawn_options = run_options
        state.extra_args = tuple(self.extra_args)
        args = [*self.extra_args, "app-server", "--listen", "stdio://"]
        state.argv = list(args)
        return args

    def stdin_payload(
        self, prompt: str, resume: ResumeToken | None, *, state: Any
    ) -> bytes | None:
        return None  # the prompt goes in turn/start

    def decode_jsonl(self, *, line: bytes) -> Any:
        # The peer already decoded the line; translate() reads state.inbound.
        return line

    async def _send_payload(
        self,
        proc: Any,
        payload: bytes | None,
        *,
        logger: Any,
        resume: ResumeToken | None,
        state: Any = None,
    ) -> None:
        # Stdin stays open. Only *write* initialize: the base starts reading
        # stdout after this returns, so nothing may wait for an answer here.
        state.proc = proc
        state.spawned_at = time.monotonic()
        state.peer = CodexRpcPeer(
            proc.stdin.send,
            write_timeout=self.write_timeout_s,
            on_server_request=lambda method, _params: self._on_server_request(
                state, method
            ),
            on_dropped=lambda method: self._on_dropped(state, method),
        )
        try:
            await state.peer.submit(
                "initialize",
                {
                    "clientInfo": {
                        "name": "untether",
                        "title": "Untether",
                        "version": __version__,
                    },
                    "capabilities": {
                        "experimentalApi": state.experimental,
                        "optOutNotificationMethods": [
                            *OPT_OUT_NOTIFICATIONS,
                            *(_EXPERIMENTAL_OPT_OUTS if state.experimental else ()),
                        ],
                    },
                },
            )
        except (CodexRpcClosed, CodexRpcWriteTimeout) as exc:
            self._stop(state, exc)

    def _stop(self, state: AppServerRunState, exc: Exception) -> None:
        logger.warning(
            "codex.app_server.write_failed",
            error=type(exc).__name__,
            detail=str(exc),
        )
        state.stopped = _STOPPED_INPUT

    async def _iter_jsonl_events(
        self,
        *,
        stdout: Any,
        stream: JsonlStreamState,
        state: Any,
        resume: ResumeToken | None,
        logger: Any,
        pid: int,
    ) -> AsyncIterator[UntetherEvent]:
        # One buffered reader on the run state, so a later reader (cancel,
        # 962-4) never loses bytes this one buffered.
        state.reader = LineReader(stdout)
        peer: CodexRpcPeer = state.peer
        # #964-3a: a live run keeps reading after its first turn.
        stream.followup_turns = state.live_mode
        cancelled = False
        idle_at_eof = False
        next_tick = time.monotonic() + self.live_poll_s
        try:
            # A run that ended before any turn (a refused thread/resume, an
            # unreadable result) has no session to keep: it ends as per-run.
            while state.stopped is None and (
                not stream.did_emit_completed
                or (state.live_mode and state.completed_turns > 0)
            ):
                line: bytes | None = None
                try:
                    # #964-3b: a live run's lifecycle runs between reads, on
                    # its own deadline whether or not frames keep arriving
                    # (one reader; a cancelled read loses nothing: the
                    # buffered stream keeps a part-read line).
                    with anyio.move_on_after(
                        max(0.0, next_tick - time.monotonic())
                        if state.live_mode
                        else None
                    ):
                        line = await state.reader.receive_line()
                except (anyio.IncompleteRead, anyio.ClosedResourceError):
                    break
                if state.live_mode and time.monotonic() >= next_tick:
                    next_tick = time.monotonic() + self.live_poll_s
                    if await self._live_tick(state):
                        break
                if line is None:
                    continue
                try:
                    state.inbound = await peer.feed(line)
                    # A server request yields no message, but its row does.
                    if state.inbound is not None or (
                        state.pending_rows and state.thread_id is not None
                    ):
                        for evt in self._handle_jsonl_line(
                            raw_line=bytes(line),  # the peer handled a LongLine
                            stream=stream,
                            state=state,
                            resume=resume,
                            logger=logger,
                            pid=pid,
                        ):
                            state.held_since = time.monotonic()
                            try:
                                yield evt
                            finally:
                                state.held_since = None
                    state.inbound = None
                    if state.unread_steers is not None:
                        unread, state.unread_steers = state.unread_steers, None
                        await _notify(state, "not_run", unread)
                    if state.goal_notice is not None:
                        text, state.goal_notice = state.goal_notice, None
                        await _notify(state, "goal", {"text": text})
                    while state.outbox and (
                        state.live_mode or not stream.did_emit_completed
                    ):
                        kind, method, params = state.outbox.pop(0)
                        if kind == "notify":
                            await peer.notify(method, params)
                        elif kind == "steer":  # #1882
                            await self._send_nobody_answers(state, peer, params)
                        elif kind == "reply":  # #963: an unreadable request
                            await peer.reply(method, params)
                        else:
                            await peer.submit(method, params)
                except (CodexRpcClosed, CodexRpcWriteTimeout) as exc:
                    self._stop(state, exc)
            idle_at_eof = _is_idle(state)
            if state.turn_open and state.completed_turns:
                # A later turn the process never finished (EOF / exit).
                yield self._turn_completed_event(
                    state, ok=False, answer=self._answer(state), error=_TURN_EXITED
                )
        except (anyio.get_cancelled_exc_class(), GeneratorExit):
            # /cancel: the bridge cancelled the run (at a read) or closed this
            # generator (at a yield). Stop the turn natively, then re-raise.
            cancelled = True
            await self._interrupt(state)
            raise
        finally:
            self._end_run(state)
            peer.close("done" if stream.did_emit_completed else "eof")
            # §16 item 4: the thread is released only once the process is
            # gone (bounded; SIGTERM after the grace), so a run resuming it
            # never meets a process that still holds it.
            with anyio.CancelScope(shield=True):
                gone = await self._close_process(state.proc)
            if gone:
                _release_thread(state)
            else:
                # Review H3: fail closed. The thread stays owned (closing: no
                # steer, no follow-up) rather than let another run resume it
                # while this process may still serve it.
                logger.warning(
                    "codex.app_server.thread_kept",
                    thread_id=state.thread_id,
                    pid=getattr(state.proc, "pid", None),
                )
            if state.live_mode and gone:
                with anyio.CancelScope(shield=True), anyio.move_on_after(5):
                    await _live_ended(state, died=idle_at_eof and not cancelled)

    @staticmethod
    def _note_goal(msg: Any, state: AppServerRunState) -> None:
        if (
            isinstance(msg, Notification)
            and msg.method in ("thread/goal/updated", "thread/goal/cleared")
            and state.thread_id in (None, msg.params.get("threadId"))
        ):
            goal = msg.params.get("goal")
            state.goal_status = goal.get("status") if isinstance(goal, dict) else None
            if state.goal_status is None:  # the next goal owes nothing for it
                state.goal_asked = state.goal_refused = False

    async def watch_goal_mode(self, handle: Any) -> None:
        """#1981: pause the goal once the chat is in a stricter mode. The turn at
        work ends as it began; none follows it. A task of the bridge's: the
        reader stands still while an answer is being sent."""
        while True:
            await anyio.sleep(self.live_poll_s)
            state = getattr(handle.stream, "engine_state", None)
            if (
                not isinstance(state, AppServerRunState)
                or not _accepting(state)
                or state.steer_closed  # it's being stopped
                or state.thread_id is None
                or state.goal_status != "active"
                or state.goal_asked
                or (mode := stricter_mode_now(state.spawn_options)) is None
            ):
                continue
            state.goal_asked, state.goal_mode = True, mode
            with contextlib.suppress(CodexRpcClosed, CodexRpcWriteTimeout):
                await state.peer.submit(*codex_reads.goal_pause(state.thread_id))

    async def pause_goal(
        self, session_id: str, *, gone: bool = False, known: bool = False
    ) -> bool | None:
        if not gone:
            return await pause_goal(session_id)
        return await super().pause_goal(session_id, gone=True, known=known)

    async def _live_tick(self, state: AppServerRunState) -> bool:
        """#964-3b: one lifecycle check of a live run, between reads. True
        ends the read loop (a close the process didn't honour in the exit
        grace: teardown escalates). Idle (no turn, no follow-up pending, no
        waiting flag) for ``idle_grace_s`` → ``idle_no_tasks``;
        ``live_max_s`` from spawn → ``abs_cap``, deferred to the turn
        boundary for at most ``abs_cap_turn_grace_s`` (#887)."""
        now = time.monotonic()
        if state.closing:
            return (
                state.closed_at is not None
                and now - state.closed_at > self.exit_grace_s
            )
        if state.lock.locked():
            # A follow-up is being written and its answer is read by this
            # task: waiting for the lock here would stall both.
            return False
        _expire_stale_start(state, now)
        over = now - state.spawned_at - state.live_max_s
        if state.live_max_s > 0 and over >= 0:
            busy = not _is_idle(state)
            if not busy or over >= self.abs_cap_turn_grace_s:
                await close_live_session(
                    state.thread_id or "",
                    "abs_cap",
                    notice=busy,
                    only_if_idle=not busy,
                )
                return False
            if not state.abs_cap_deferred:
                state.abs_cap_deferred = True
                logger.info(
                    "codex.live_session.abs_cap_deferred",
                    session_id=state.thread_id,
                    cap_s=state.live_max_s,
                    grace_s=self.abs_cap_turn_grace_s,
                )
        if not _is_idle(state) or state.waiting:
            state.idle_since = None  # a turn, a follow-up or an approval
            return False
        if state.idle_since is None:
            state.idle_since = now
        elif now - state.idle_since >= state.idle_grace_s:
            await close_live_session(
                state.thread_id or "", "idle_no_tasks", only_if_idle=True
            )
        return False

    @staticmethod
    def _end_run(state: AppServerRunState) -> None:
        """The run is over: no more steers into it (#964; a steer still
        waiting stays unconfirmed, never re-queued), no waiting flags, and a
        later tap on one of its cards reads "session ended" (#963)."""
        state.closing = True
        for wait in state.steer_waits.values():
            wait.done.set()
        state.steer_waits.clear()
        if state.pending_start is not None:
            state.pending_start.done.set()
            state.pending_start = None
        state.waiting.clear()
        state.live_wakeups.clear()
        cards = state.cards
        if cards is None:
            return
        approvals._RUNS.pop(cards.session_key, None)
        dropped = drop_session(cards.session_key)
        if dropped:
            logger.info("codex.app_server.approvals_dropped", cleaned=dropped)

    async def _interrupt(self, state: AppServerRunState) -> None:
        """``turn/interrupt`` for the *current* turn, bounded and shielded:
        Codex ends it in ~0.1 s and exits once stdin closes, so teardown finds
        it gone. On timeout the base teardown's SIGTERM is the fallback.

        §16 item 3: the target is the open turn by its id (a later turn of a
        live run too); in the window where a follow-up is written but its
        turn isn't known yet, that turn is waited for first. Idle: nothing
        to interrupt. One reader: the run's own buffered stream."""
        peer = state.peer
        target = state.turn_id if state.turn_open or not state.completed_turns else None
        if (
            state.stopped is not None
            or state.thread_id is None
            or (target is None and state.pending_start is None)
        ):
            peer.close("cancelled")  # handshake or idle: plain teardown
            return
        started = time.monotonic()
        ok = False
        with (
            anyio.CancelScope(shield=True),
            anyio.move_on_after(self.interrupt_bound_s),
        ):
            try:
                while target is None:
                    msg = await self._read_message(state)
                    self._note_goal(msg, state)
                    target = self._started_turn(msg, state)
                # Never await the answer: this loop is the only reader.
                await peer.submit(
                    "turn/interrupt", {"threadId": state.thread_id, "turnId": target}
                )
                while not ok:
                    msg = await self._read_message(state)
                    self._note_goal(msg, state)
                    self._note_late_usage(msg, state)
                    await self._note_late_read(msg, state)
                    # An error answer ("no active turn") is ignored; the
                    # target's turn/completed (interrupted, or a finish that
                    # won the race) ends it. Another turn's never does.
                    ok = (
                        isinstance(msg, Notification)
                        and msg.method == "turn/completed"
                        and msg.params.get("threadId") == state.thread_id
                        and (msg.params.get("turn") or {}).get("id") == target
                    )
                peer.close("cancelled")
                with contextlib.suppress(Exception):
                    await state.proc.stdin.aclose()
                await state.proc.wait()
            except Exception as exc:  # noqa: BLE001 — best effort; teardown follows
                logger.warning(
                    "codex.app_server.interrupt_failed", error=type(exc).__name__
                )
        peer.close("cancelled")
        # Codex never completes items open at an interrupt (D19); the bridge
        # has stopped reading, so they're closed here and not shown.
        closed = len(state.open_items)
        state.open_items.clear()
        logger.info(
            "codex.app_server.interrupt",
            ok=ok,
            turn_id=target,
            elapsed_s=round(time.monotonic() - started, 3),
            open_items_closed=closed,
        )

    def _note_late_usage(self, msg: Any, state: AppServerRunState) -> None:
        """#1792: a token update still unread when the run was cancelled."""
        if (
            isinstance(msg, Notification)
            and msg.method == "thread/tokenUsage/updated"
            and msg.params.get("threadId") == state.thread_id
        ):
            with contextlib.suppress(msgspec.ValidationError):
                params = cas.decode_notification(msg.method, msg.params)
                self._on_token_usage(params.token_usage, state=state)

    @staticmethod
    async def _note_late_read(msg: Any, state: AppServerRunState) -> None:
        """#1911: Codex read a steer while the run was being cancelled. No row
        any more, but it isn't reported as unread."""
        if not (
            isinstance(msg, Notification)
            and msg.method == "item/started"
            and msg.params.get("threadId") == state.thread_id
        ):
            return
        item = msg.params.get("item")
        command_uuid = item.get("clientId") if isinstance(item, dict) else None
        if state.steer_texts.pop(command_uuid, None) is not None:
            await _notify(state, "read", {"command_uuid": command_uuid})

    @staticmethod
    async def _read_message(state: AppServerRunState) -> Any:
        """One message through the run's buffered reader (a part-read line
        is never lost) and its peer."""
        line = await state.reader.receive_line()
        return await state.peer.feed(line)

    @staticmethod
    def _started_turn(msg: Any, state: AppServerRunState) -> str | None:
        """While cancelling a written follow-up: the id of the turn it
        started (its turn/started or its turn/start answer), else None."""
        if (
            isinstance(msg, Notification)
            and msg.method == "turn/started"
            and msg.params.get("threadId") == state.thread_id
        ):
            return (msg.params.get("turn") or {}).get("id")
        wait = state.pending_start
        if isinstance(msg, Response) and wait is not None and msg.id == wait.rid:
            if msg.error is not None:
                raise RuntimeError("follow-up refused")  # nothing started
            turn = (
                (msg.result or {}).get("turn") if isinstance(msg.result, dict) else None
            )
            return turn.get("id") if isinstance(turn, dict) else None
        return None

    async def _close_process(self, proc: Any) -> bool:
        """Close stdin (the app-server exits in ~0.1 s), then bounded waits:
        the exit grace, SIGTERM and ``_KILL_ESCALATION_S``, then SIGKILL and
        the same again to reap it. True once the process is confirmed gone
        (review H3: only then may its thread be released)."""
        with contextlib.suppress(Exception):
            await proc.stdin.aclose()
        if await self._exited(proc, self.exit_grace_s):
            return True
        logger.warning("codex.app_server.exit_timeout", pid=proc.pid)
        terminate_process(proc)
        if await self._exited(proc, self._KILL_ESCALATION_S):
            return True
        logger.warning("codex.app_server.exit_killed", pid=proc.pid)
        kill_process(proc)
        return await self._exited(proc, self._KILL_ESCALATION_S)

    @staticmethod
    async def _exited(proc: Any, timeout: float) -> bool:  # noqa: ASYNC109
        with anyio.move_on_after(timeout):
            await proc.wait()
        return proc.returncode is not None

    # --- translation ---------------------------------------------------------

    def translate(
        self,
        data: Any,
        *,
        state: AppServerRunState,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
    ) -> list[UntetherEvent]:
        msg = state.inbound
        if isinstance(msg, Response):
            try:
                return self._on_response(msg, state=state, resume=resume)
            except (msgspec.ValidationError, TypeError, ValueError) as exc:
                # A handshake step that can't go on would leave the run
                # waiting forever: end it instead.
                logger.error(
                    "codex.app_server.bad_result", method=msg.method, error=str(exc)
                )
                return [
                    self._error(
                        state,
                        resume,
                        f"codex app-server sent an unreadable {msg.method} result",
                    )
                ]
        events: list[UntetherEvent] = []
        if isinstance(msg, Notification):
            events = self._on_notification(
                msg, state=state, resume=resume, found_session=found_session
            )
        elif isinstance(msg, ServerRequest) and msg.method == approvals.USER_INPUT:
            events = self._question_card(msg, state)
        elif isinstance(msg, ServerRequest):
            events = self._approval_card(msg, state)
        return self._flush_rows(state, events)

    @staticmethod
    def _flush_rows(
        state: AppServerRunState, events: list[UntetherEvent]
    ) -> list[UntetherEvent]:
        """Rows raised outside a translated line (warnings before the thread,
        server requests) go out once the StartedEvent has (3-event contract)."""
        if state.thread_id is None or not state.pending_rows:
            return events
        if any(isinstance(e, StartedEvent) for e in events):
            return events  # _on_thread placed them after it
        rows = list(state.pending_rows)
        state.pending_rows.clear()
        return [*rows, *events]

    def _rows(
        self, state: AppServerRunState, rows: list[UntetherEvent]
    ) -> list[UntetherEvent]:
        if state.thread_id is None:
            state.pending_rows.extend(rows)
            return []
        return rows

    def _error(
        self,
        state: AppServerRunState,
        resume: ResumeToken | None,
        error: str,
        usage: dict[str, Any] | None = None,
    ) -> CompletedEvent:
        token = (
            ResumeToken(engine=ENGINE, value=state.thread_id)
            if state.thread_id
            else resume
        )
        if state.superseded_cards:
            # #965: a failed replacement plan still retires the older cards
            # (supersede() already made them unanswerable). No newer one came.
            from ..utils import antigravity_plan

            retired = antigravity_plan.retire(state.superseded_cards, "closed")
            state.superseded_cards = []
            if retired:
                usage = {**(usage or {}), RETIRED_CARDS_KEY: retired}
        # An answer that arrived before the failure is kept; the bridge
        # appends the error to it (#53760).
        return state.factory.completed_error(
            error=error,
            answer=self._answer(state),
            resume=token,
            usage=self._run_usage(state, usage, ok=False),
        )

    def _run_usage(
        self, state: AppServerRunState, usage: dict[str, Any] | None, *, ok: bool = True
    ) -> dict[str, Any] | None:
        """``CompletedEvent.usage``: exec's five token keys from ``total``
        (thread-cumulative, the backend's declared scope, #850), plus
        ``context`` and ``compaction`` for the ``runner.completed`` log
        (#832), *usage* and the #1240 flag."""
        out: dict[str, Any] = {}
        if state.tokens is not None:
            out = {f: getattr(state.tokens, f) for f in codex_schema.CODEX_USAGE_FIELDS}
            state.tokens_unreported = False
        if state.context is not None:
            pct, used, window = state.context
            out["context"] = {
                "pct": pct,
                "used": used,
                "window": window,
                "model": state.model,
            }
        if state.compactions:
            # Mid-turn (auto); a /compact run overrides this (#964).
            out["compaction"] = {"count": state.compactions, "trigger": "auto"}
        if state.unattended_denied:
            # #835: the bridge's footer line for an unattended run's denials.
            denied: dict[str, int] = {}
            for kind in state.unattended_denied:
                denied[kind] = denied.get(kind, 0) + 1
            out["unattended"] = {
                "trigger": state.unattended,
                "mode": self._permission_mode(),
                "denied": denied,
            }
            if denied.keys() == {approvals.kind_name(approvals.USER_INPUT)}:
                out["unattended"]["hint"] = _QUESTION_HINT  # #1882: no mode helps
            elif state.plan_hint:
                out["unattended"]["hint"] = state.plan_hint  # #965 plan mode
        out.update(usage or {})
        # A failed turn (auth, model) isn't a write that failed (#1525).
        read_only = ok and not state.plan and state.tier.sandbox == "read-only"
        out = self._read_only_unattended(
            out or None, state.tier.label if read_only else None
        )
        return self._untrusted_usage(state, out or None)

    def _on_server_request(self, state: AppServerRunState, method: str) -> Any:
        """The peer's observer: an approval in an attended run is deferred to
        a card (#963); anything else the peer declines, and this adds the
        row (🔒 once per run when unattended, #835). A question (#965) is
        deferred to the ask keyboard unless Ask mode is off; the peer then
        answers ``{"answers": {}}`` and a quiet note says so."""
        if method in approvals.APPROVAL_METHODS or method == approvals.USER_INPUT:
            if state.cards is not None and (
                method != approvals.USER_INPUT or state.ask_questions is not False
            ):
                return DEFER
            if state.unattended is not None:
                self._unattended_decline(state, method)
                return None
        if method == approvals.USER_INPUT and state.ask_questions is False:
            self._ask_off_note(state)
            return None
        state.server_requests += 1
        title = (
            _APPROVAL_DECLINED_NOTE
            if method in approvals.APPROVAL_METHODS
            else f"{_WARNING} Codex sent a request Untether doesn't support yet"
            f" (`{method}`); declined"
        )
        row = state.factory.action_completed(
            action_id=f"codex.server_request.{state.server_requests}",
            kind="warning",
            title=title,
            detail={"method": method},
            ok=True,
            level="warning",
        )
        state.pending_rows.append(row)
        return None

    # --- #963 approval cards ---------------------------------------------------

    @staticmethod
    def _ask_off_note(state: AppServerRunState) -> None:
        logger.info("codex.app_server.question.ask_off")
        state.pending_rows.append(
            state.factory.action_completed(
                action_id="codex.question_off",
                kind="note",
                title="❓ Codex asked a question; Ask mode is off, so it"
                " carries on with its best judgement",
                ok=True,
                level="info",
            )
        )

    def _unattended_decline(self, state: AppServerRunState, method: str) -> None:
        """A request in a cron/webhook run (none expected under ``never``):
        the peer declines it; Claude's #835 row, log and footer count."""
        kind = approvals.kind_name(method)
        state.unattended_denied.append(kind)
        logger.warning(
            "permission.unattended_deny",
            tool_name=kind,
            trigger_source=state.unattended,
            session_id=state.thread_id,
            permission_mode=self._permission_mode(),
            turn_denials=len(state.unattended_denied),
        )
        if len(state.unattended_denied) > 1:
            return
        state.pending_rows.append(
            state.factory.action_completed(
                action_id="codex.unattended_deny",
                kind="note",
                title=f"\N{LOCK} Unattended run — declined a {kind} request:"
                " nobody to approve it",
                ok=False,
                level="warning",
            )
        )

    @staticmethod
    def _on_dropped(state: AppServerRunState, method: str | None) -> None:
        """#907: the peer dropped a notification too long to read. Which item
        it was for is unknown, so any recorded change may be out of date."""
        if method in (None, "item/started", "item/fileChange/patchUpdated"):
            state.file_changes.clear()

    @staticmethod
    def _can_show(changes: list[Any] | None, grant_root: str | None) -> bool:
        """#907: whether a file card has something to review. The request
        itself never carries the change, only its item id."""
        if not changes:
            return changes is not None and bool(grant_root)
        return all(isinstance(c, dict) and c.get("path") for c in changes)

    def _approval_card(
        self, msg: ServerRequest, state: AppServerRunState
    ) -> list[UntetherEvent]:
        """A deferred request → its card, registered for a tap."""
        cards = state.cards
        params = cas.decode_request(msg.method, msg.params)
        if cards is None or params is None:
            # Shape Untether can't read: decline it, as the peer would have.
            logger.warning("codex.app_server.approval_unreadable", method=msg.method)
            decline = DECLINE_HANDLERS[msg.method](msg.params)
            state.outbox.append(("reply", msg.id, decline))  # type: ignore[arg-type]
            return []
        file_changes = (
            state.file_changes.get(params.item_id)
            if isinstance(params, cas.FileChangeApprovalParams)
            else None
        )
        if isinstance(params, cas.FileChangeApprovalParams) and not self._can_show(
            file_changes, params.grant_root
        ):
            # #907: never offer Approve for a change the card can't show.
            logger.warning("codex.app_server.approval_unreviewable", method=msg.method)
            decline = DECLINE_HANDLERS[msg.method](msg.params)
            state.outbox.append(("reply", msg.id, decline))  # type: ignore[arg-type]
            state.server_requests += 1
            return [
                state.factory.action_completed(
                    action_id=f"codex.server_request.{state.server_requests}",
                    kind="warning",
                    title=_CHANGE_NOT_SHOWN_NOTE,
                    detail={"method": msg.method},
                    ok=True,
                    level="warning",
                )
            ]
        request_id = approvals.new_request_id()
        card = approvals.build_card(
            request_id,
            msg.method,
            params,
            subagent=params.thread_id != state.thread_id,
            file_changes=file_changes,
            diff_preview=state.diff_preview,
        )
        action_id = f"codex.approval.{request_id}"
        register(
            request_id,
            session_key=cards.session_key,
            responder=approvals.RESPONDER,
            tool_name=approvals.kind_name(msg.method),
            tool_input={"decisions": card.decisions},
            kind="tool",
        )
        cards.pending[request_id] = approvals.Pending(
            rpc_id=msg.id,
            method=msg.method,
            action_id=action_id,
            label=card.label,
            decisions=card.decisions,
            # §16 item 5: the main turn it arrived in (a sub-agent's card too).
            turn_id=state.turn_id,
        )
        cards.by_rpc[msg.id] = request_id
        logger.info(
            "codex.app_server.approval",
            request_id=request_id,
            method=msg.method,
            subagent=params.thread_id != state.thread_id,
            decisions=sorted(card.decisions),
        )
        return [
            state.factory.action_started(
                action_id=action_id,
                kind="warning",
                title=card.title,
                detail={
                    "request_id": request_id,
                    "request_type": msg.method,
                    "inline_keyboard": {"buttons": card.buttons},
                    "line_breaks": True,
                },
            )
        ]

    def _question_card(
        self, msg: ServerRequest, state: AppServerRunState
    ) -> list[UntetherEvent]:
        """#965: a deferred ``requestUserInput`` → the shared ask keyboard
        (Antigravity's gate questions are the model), registered for a tap
        or a typed reply."""
        cards = state.cards
        params = cas.decode_request(msg.method, msg.params)
        questions, ids = (
            approvals.question_flow(params) if params is not None else ([], {})
        )
        if cards is None or not questions:
            logger.warning("codex.app_server.question_unreadable")
            state.outbox.append(("reply", msg.id, {"answers": {}}))  # type: ignore[arg-type]
            return []
        return [self._ask_card(state, cards, msg.id, msg.method, questions, ids)]

    def _async_question_rows(
        self,
        item: cas.AgentMessageItem,
        state: AppServerRunState,
    ) -> list[UntetherEvent]:
        """#1850: Codex can wait for the answer inside the turn, so the question
        gets its card now. Nobody to ask (cron/webhook, Ask mode off): the
        final has the text, and Codex is told not to wait (#1882)."""
        cards, questions = state.cards, approvals.async_questions(item)
        if cards is None or state.ask_questions is False:
            self._nobody_answers(state)
            return []
        if not questions:
            return []
        ids = {q["question"]: q["question"] for q in questions}
        method = approvals.ASYNC_QUESTION
        return [self._ask_card(state, cards, item.id, method, questions, ids)]

    def _nobody_answers(self, state: AppServerRunState) -> None:
        """#1882: the async tool takes no empty answer, and Codex can sleep for
        12 hours waiting for one: only a steer wakes it. Not in
        ``steer_texts``, so its echo makes no row."""
        if state.unattended is not None:
            self._unattended_decline(state, approvals.USER_INPUT)
        else:
            self._ask_off_note(state)
        state.outbox.append(
            (
                "steer",
                "turn/steer",
                {
                    "threadId": state.thread_id,
                    "expectedTurnId": state.turn_id,
                    "input": [{"type": "text", "text": _NOBODY_ANSWERS}],
                    "clientUserMessageId": str(uuid.uuid4()),
                },
            )
        )

    @staticmethod
    async def _send_nobody_answers(
        state: AppServerRunState, peer: Any, params: dict[str, Any] | None
    ) -> None:
        """Only while the turn that asked is open: checked under the writer
        lock, so a /cancel's closed steer window holds here too."""
        turn_id = (params or {}).get("expectedTurnId")

        def still_open() -> bool:
            return (
                state.turn_open
                and state.turn_id == turn_id
                and not (state.closing or state.steer_closed)
            )

        try:
            await peer.submit("turn/steer", params, guard=still_open)
        except CodexRpcClosed as exc:
            if exc.args != ("guard",):  # a broken pipe ends the run
                raise
            logger.info("codex.app_server.steer_unsent", reason="turn_over")

    @staticmethod
    def _ask_card(
        state: AppServerRunState,
        cards: approvals.CodexApprovals,
        rpc_id: int | str,
        method: str,
        questions: list[dict[str, Any]],
        ids: dict[str, str],
    ) -> UntetherEvent:
        request_id = approvals.new_request_id()
        action_id = f"codex.question.{request_id}"
        channel = get_run_channel_id() or 0
        register(
            request_id,
            session_key=cards.session_key,
            responder=approvals.RESPONDER,
            tool_name="request_user_input",
            tool_input={"questions": questions},
            kind="ask",
        )
        flow = AskQuestionState(
            request_id=request_id,
            channel_id=channel,
            questions=questions,
            steer_uuid=str(uuid.uuid4())
            if method == approvals.ASYNC_QUESTION
            else None,
        )
        _ASK_QUESTION_FLOWS[request_id] = flow
        _PENDING_ASK_REQUESTS[request_id] = (channel, questions[0]["question"])
        secret = any(q.get("secret") for q in questions)
        cards.pending[request_id] = approvals.Pending(
            rpc_id=rpc_id,
            method=method,
            action_id=action_id,
            label="question",
            decisions={},
            turn_id=state.turn_id,
            ids=ids,
            secret=secret,
            answer_uuid=flow.steer_uuid or "",
        )
        cards.by_rpc[rpc_id] = request_id
        logger.info(
            "codex.app_server.question",
            request_id=request_id,
            method=method,
            questions=len(questions),
            options=[len(q["options"]) + len(q["more"]) for q in questions],
            secret=secret,
        )
        return state.factory.action_started(
            action_id=action_id,
            kind="warning",
            title=format_question_message(flow),
            detail={
                "request_id": request_id,
                "tool_name": "ask_question",
                "ask_question": questions[0]["question"],
                "ask_flow": True,
                "literal_title": True,
                "line_breaks": True,
                "inline_keyboard": {"buttons": get_question_option_buttons(flow)},
            },
        )

    def _on_request_resolved(
        self, params: cas.ServerRequestResolvedParams, state: AppServerRunState
    ) -> list[UntetherEvent]:
        """Codex is done with a request: after our answer (close the card with
        it) or on its own, e.g. the turn ended (withdraw, #684)."""
        cards = state.cards
        request_id = cards.by_rpc.pop(params.request_id, None) if cards else None
        pending = cards.pending.pop(request_id, None) if cards and request_id else None
        if pending is None or request_id is None:
            return []
        return [self._close_card(state, request_id, pending)]

    def _close_card(
        self, state: AppServerRunState, request_id: str, pending: approvals.Pending
    ) -> UntetherEvent:
        # serverRequest/resolved carries no reason (0.179.0): we know we interrupted.
        cancelled = state.interrupted_turn is not None and pending.turn_id in (
            None,
            state.interrupted_turn,
        )
        if pending.method in approvals.QUESTIONS:
            if pending.answer is None:
                withdraw(request_id)
                logger.info(
                    "codex.app_server.question.withdrawn",
                    request_id=request_id,
                    cancelled=cancelled,
                )
                title = (
                    approvals.QUESTION_CANCELLED
                    if cancelled
                    else approvals.QUESTION_WITHDRAWN
                    if pending.method == approvals.USER_INPUT
                    else approvals.QUESTION_LEFT_OPEN
                )
                ok = False
            else:
                # D5: never the answer itself on a secret question's row.
                title, ok = (
                    (
                        approvals.QUESTION_ANSWERED_SECRET
                        if pending.secret
                        else approvals.QUESTION_ANSWERED
                    ),
                    True,
                )
            return state.factory.action_completed(
                action_id=pending.action_id,
                kind="warning",
                title=title,
                ok=ok,
                detail={
                    "request_id": request_id,
                    # Read: the bridge owes no "send it again" (#1876).
                    **(
                        {"absorbed_command_uuid": pending.read_uuid}
                        if pending.read_uuid
                        else {}
                    ),
                },
            )
        if pending.answer is None:
            withdraw(request_id)
            logger.info(
                "codex.app_server.approval.withdrawn",
                request_id=request_id,
                cancelled=cancelled,
            )
            title = f"{_CANCELLED if cancelled else _WITHDRAWN}: {pending.label}"
            ok = False
        else:
            title = f"{approvals.ANSWER_TITLES[pending.answer]}: {pending.label}"
            ok = pending.answer in {"approve", "session", "always"}
            state.card_stop = state.card_stop or pending.answer == "stop"
            if pending.answer == "stop" and state.goal_status == "active":
                self._pause_goal_soon(state, None)  # #1980
        return state.factory.action_completed(
            action_id=pending.action_id,
            kind="warning",
            title=title,
            ok=ok,
            detail={"request_id": request_id},
        )

    def _retire_cards(
        self, state: AppServerRunState, turn_id: str | None = None
    ) -> list[UntetherEvent]:
        """Cards still open when their turn ends: Codex has cleared them.
        Only that turn's (§16 item 5); ``None`` retires every card."""
        cards = state.cards
        if cards is None or not cards.pending:
            return []
        ending = [
            rid
            for rid, p in cards.pending.items()
            if turn_id is None or p.turn_id in (None, turn_id)
        ]
        rows = []
        for rid in ending:
            pending = cards.pending.pop(rid)
            if pending.method == approvals.ASYNC_QUESTION:
                pending.answer = None  # #1850: Codex never read it (no echo)
            cards.by_rpc.pop(pending.rpc_id, None)
            rows.append(self._close_card(state, rid, pending))
        return rows

    def _review_rows(
        self, msg: Notification, state: AppServerRunState
    ) -> list[UntetherEvent]:
        """🛡️ rows for Codex's auto-review: no card, no push (the reviewer
        decides). The payload is ``[UNSTABLE]``: read loosely, never fail."""
        phase = "started" if msg.method.endswith("/started") else "completed"
        row_id, title, ok, warn = approvals.review_row(phase, msg.params)
        review = msg.params.get("review")
        logger.info(
            "codex.app_server.auto_review",
            phase=phase,
            status=review.get("status") if isinstance(review, dict) else None,
            row=row_id,
        )
        if phase == "started":
            state.open_items[row_id] = ("note", title)
            row = state.factory.action_started(
                action_id=row_id, kind="note", title=title
            )
        else:
            state.open_items.pop(row_id, None)
            row = state.factory.action_completed(
                action_id=row_id,
                kind="note",
                title=title,
                ok=ok,
                level="warning" if warn else "info",
            )
        return self._rows(state, [row])

    @staticmethod
    def _cache_file_change(state: AppServerRunState, method: str, params: Any) -> None:
        """Keep each fileChange item's changes for its card's diff, from any
        thread (a sub-agent's request arrives on this connection too). P-B
        (0.171.0): ``item/started`` comes ~5 ms before the request."""
        if isinstance(params, cas.PatchUpdatedParams):
            item_id, changes = params.item_id, list(params.changes)
        else:
            item = params.item if isinstance(params, cas.ItemParams) else {}
            item_id, changes = item.get("id"), item.get("changes")
            if item.get("type") != "fileChange" or not isinstance(item_id, str):
                return
        state.file_changes.pop(item_id, None)
        if method != "item/completed" and isinstance(changes, list):
            state.file_changes[item_id] = changes
            # Not cleared per turn: a sub-agent's item can outlive the main
            # turn (#907). An evicted one is declined, never shown empty.
            if len(state.file_changes) > _MAX_FILE_CHANGES:
                del state.file_changes[next(iter(state.file_changes))]

    def _warning_rows(
        self, state: AppServerRunState, method: str, text: str
    ) -> list[UntetherEvent]:
        """warning / configWarning / deprecationNotice: one ⚠️ row per
        message per run (#987), paths and URLs masked (#1066, #1151)."""
        if method == "deprecationNotice":
            logger.info("codex.app_server.deprecation", summary=text[:200])
        if not text or text in state.seen_warnings:
            return []
        state.seen_warnings.add(text)
        if text.startswith(_UNTRUSTED_CONFIG_WARNING_PREFIX):
            # #1240: the same row and footer as exec's stderr notice.
            state.untrusted_project_config = True
            logger.info("codex.project_config_untrusted", cwd=state.cwd)
            return self._rows(state, self._untrusted_note(state))
        message = redact_url_secrets(_warning_display_text(text))
        row = state.factory.action_completed(
            action_id=f"codex.warning.{len(state.seen_warnings)}",
            kind="warning",
            title=f"{_WARNING} {message}",
            detail={"message": message, "source": method},
            ok=True,
            message=message,
            level="warning",
        )
        return self._rows(state, [row])

    def _item_rows(
        self,
        phase: ActionPhase,
        raw: Any,
        *,
        state: AppServerRunState,
        turn_id: str | None = None,
    ) -> list[UntetherEvent]:
        item = cas.decode_thread_item(raw)
        if isinstance(item, cas.AgentMessageItem):
            # Text arrives whole on item/completed (deltas are opted out).
            if phase != "completed":
                return []
            self._note_moderation(item, state)
            if item.delivery == "async" and item.questions:
                if any(q.id == item.id for q in state.async_questions):
                    return []
                if turn_id and turn_id != state.turn_id:
                    # That turn's answer is out: it's no question of this one.
                    logger.warning("codex.app_server.question_too_late")
                    return []
                # #1688: a later final_answer must not hide the question
                # (``_answer`` keeps it; ``_plan_outcome`` adds its card).
                state.async_questions.append(item)
                return self._async_question_rows(item, state)
            state.turn_agent_messages.append(
                _AgentMessageSummary(text=item.text, phase=item.phase)
            )
        if isinstance(item, cas.GenericItem) and item.type == "plan":
            # #965: the completed text is authoritative (deltas opted out).
            text = item.raw.get("text")
            if phase == "completed" and isinstance(text, str) and text.strip():
                state.plan_text = text
            return []
        exec_item = _exec_item(item)
        if isinstance(exec_item, codex_schema.ReasoningItem) and not exec_item.text:
            return []  # summaries arrive on item/completed, when enabled
        if exec_item is not None:
            rows = _translate_item_event(phase, exec_item, factory=state.factory)
        else:
            rows = self._other_item_rows(phase, item, state=state)
        for row in rows:
            if not isinstance(row, ActionEvent):
                continue
            if row.phase == "started":
                state.open_items[row.action.id] = (row.action.kind, row.action.title)
            elif row.phase == "completed":
                state.open_items.pop(row.action.id, None)
        return rows

    def _other_item_rows(
        self, phase: ActionPhase, item: cas.ThreadItem, *, state: AppServerRunState
    ) -> list[UntetherEvent]:
        """Items exec never emits: sub-agent calls, image views, and a
        generic row for any type Untether doesn't model (logged once)."""
        if item.type in _SILENT_ITEM_TYPES or phase == "updated":
            return []
        kind = "tool"
        status = ""
        detail: dict[str, Any] | None = None
        match item:
            case cas.ContextCompactionItem():
                # #832: Codex compacting mid-turn (auto); same row as Claude.
                kind = "note"
                title = _COMPACTING_TITLE
                if phase == "completed":
                    state.compactions += 1
                    title = _COMPACTED_TITLE
                    # #1182: the event the session compaction count counts.
                    detail = {"compaction": True}
                    logger.info(
                        "codex.compaction.completed",
                        thread_id=state.thread_id,
                        count=state.compactions,
                    )
            case cas.SleepItem():
                # Codex's ``clock.sleep`` (seen in 964-0): an expected wait
                # with a known end, read by the bridge's stall monitor.
                title = f"\N{HOURGLASS WITH FLOWING SAND} sleeping {format_duration(item.duration_ms / 1000)}"
                if phase == "started":
                    state.live_wakeups[item.id] = (
                        time.monotonic() + item.duration_ms / 1000
                    )
                else:
                    state.live_wakeups.pop(item.id, None)
            case cas.CollabAgentToolCallItem():
                kind, status = "subagent", item.status
                title = item.prompt or item.tool or "sub-agent"
            case cas.SubAgentActivityItem():
                # #1448: the agent's name is the last segment of its path.
                kind = "subagent"
                status = "interrupted" if item.kind == "interrupted" else ""
                verb = _SUBAGENT_ACTIVITY_VERBS.get(item.kind, item.kind)
                name = item.agent_path.rstrip("/").rsplit("/", 1)[-1]
                # The renderer already prefixes ``subagent:``.
                title = f"{verb} {name}".strip()
            case cas.ImageViewItem():
                title = f"view image {relativize_path(item.path)}".strip()
            case _:
                item_type = item.type or "item"
                if item_type not in _UNKNOWN_ITEMS_LOGGED:
                    _UNKNOWN_ITEMS_LOGGED.add(item_type)
                    logger.info("codex.app_server.unknown_item", item_type=item_type)
                raw_status = (
                    item.raw.get("status")
                    if isinstance(item, cas.GenericItem)
                    else None
                )
                status = raw_status if isinstance(raw_status, str) else ""
                title = item_type
        action_id = getattr(item, "id", None) or f"codex.item.{item.type}"
        if phase == "started":
            return [
                state.factory.action_started(
                    action_id=action_id, kind=kind, title=title
                )
            ]
        return [
            state.factory.action_completed(
                action_id=action_id,
                kind=kind,
                title=title,
                ok=status in {"", "completed"},
                detail=detail,
            )
        ]

    def _note_moderation(
        self, item: cas.AgentMessageItem, state: AppServerRunState
    ) -> None:
        # PLAN Q6: shown as sent; logged once per run (display is untyped, E2).
        moderation = item.moderation or {}
        if state.moderation_logged or moderation.get("moderated") is not True:
            return
        state.moderation_logged = True
        display = moderation.get("display")
        logger.info(
            "codex.app_server.moderated",
            mode=display.get("mode") if isinstance(display, dict) else None,
        )

    def _close_open_items(
        self, state: AppServerRunState, status: str
    ) -> list[UntetherEvent]:
        """Codex leaves items open when a turn fails or is interrupted (D19):
        close each before the final, so no row stays running."""
        rows: list[UntetherEvent] = [
            state.factory.action_completed(
                action_id=action_id,
                kind=kind,  # type: ignore[arg-type]
                title=title,
                detail={"status": status},
                ok=False,
            )
            for action_id, (kind, title) in state.open_items.items()
        ]
        state.open_items.clear()
        return rows

    @staticmethod
    def _answer(state: AppServerRunState) -> str:
        messages = state.turn_agent_messages
        selected = _select_final_answer(messages)
        for item in reversed(state.async_questions):
            # #1688: Codex's own text for its async question (title and
            # "- option" lines), before whatever it said next.
            question = item.text.strip()
            if question and question not in (selected or ""):
                selected = f"{question}\n\n{selected}" if selected else question
        if selected is None and state.plan_text:
            return state.plan_text  # #965: a plan turn has no agent message
        if selected is None and messages:
            selected = messages[-1].text
        plan = (state.plan_text or "").strip()
        if selected and plan and plan not in selected:
            # #1522: a sentence before <proposed_plan> must not hide the plan
            # the Approve card asks about.
            return f"{selected}\n\n{state.plan_text}"
        return selected or ""

    # --- 965-2 plan card (reuses ``utils/antigravity_plan``, D4) ---------------

    @staticmethod
    def _plan_card_bookkeeping(
        state: AppServerRunState,
        mode: str | None,
        prompt: str,
        resume: ResumeToken | None,
        run_options: Any,
    ) -> None:
        """At spawn: a plan run retires the thread's older cards (their plan
        is being rewritten, #1074); the run an Approve queued takes the
        approval (its ``📋 Plan (approved)`` header)."""
        from ..utils import antigravity_plan

        state.plan_auto = mode == "plan-auto"
        if state.plan and state.unattended is not None:
            state.plan_hint = antigravity_plan.unattended_hint(
                state.unattended, permission_mode_source(run_options), engine=ENGINE
            )
        if resume is None or resume.is_continue:
            return
        if not state.plan and prompt.rstrip().endswith(
            antigravity_plan.CODEX_APPROVE_PROMPT
        ):
            # endswith: a preamble may come first.
            plan = antigravity_plan.take_approved(resume.value)
            state.approved_plan = plan.name if plan is not None else None
        # #1474: any run on the thread retires its open cards, not only a
        # plan run (after /planmode off an Approve would act outside plan
        # mode). The approved card is already ``approve``, so it's kept.
        state.superseded_cards = antigravity_plan.turn_started(resume.value)

    @staticmethod
    def _retire_plan_cards(state: AppServerRunState) -> None:
        """#1822: a later turn of a live session (a follow-up, or one Codex
        starts itself), or a ``/continue`` once its thread is known."""
        from ..utils import antigravity_plan

        if state.thread_id is not None:
            state.superseded_cards.extend(
                antigravity_plan.turn_started(state.thread_id)
            )

    def _plan_outcome(
        self, state: AppServerRunState, answer: str
    ) -> tuple[str, dict[str, Any] | None]:
        """A finished turn's plan card (#965-2): attended plan turns with a
        ``plan`` item get Approve / Deny / Keep planning (``plan-auto``: the
        card already approved, ``auto_approve`` for the bridge to queue the
        run, unless the chat is stricter by now, a newer message waits or
        Codex missed one, #1874); unattended ones a 🔒 footer instead (#835). No plan item: no
        card and no note (Codex may just answer)."""
        from ..utils import antigravity_plan
        from ..utils.paths import (
            get_run_channel_id,
            get_run_context,
            get_run_sender_id,
            get_run_thread_id,
        )

        usage: dict[str, Any] = {}
        if state.approved_plan is not None:
            header = antigravity_plan.approved_header(state.approved_plan)
            answer = f"{header}\n\n{answer}" if answer else header
            state.approved_plan = None
        if state.plan and state.plan_text and state.thread_id:
            if state.unattended is not None:
                label = antigravity_plan.UNATTENDED_DENIED_LABEL
                state.unattended_denied.append(label)  # the 🔒 footer's count
                logger.warning(
                    "permission.unattended_deny",
                    tool_name=label,
                    trigger_source=state.unattended,
                    session_id=state.thread_id,
                    permission_mode=self._permission_mode(),
                    reason="plan_mode",
                )
            else:
                base = get_run_base_dir()
                name = _plan_name(state.plan_text)
                pending = antigravity_plan.register(
                    engine=ENGINE,
                    conversation_id=state.thread_id,
                    name=name,
                    channel_id=get_run_channel_id(),
                    thread_id=get_run_thread_id(),
                    context=get_run_context(),
                    cwd=str(base) if base is not None else None,
                    originator=get_run_sender_id(),
                )
                state.superseded_cards.extend(pending.extra.get("superseded", ()))
                card: dict[str, Any] = {
                    "id": pending.request_id,
                    "text": antigravity_plan.card_text(name, engine=ENGINE),
                    "buttons": antigravity_plan.keyboard(
                        pending.request_id, engine=ENGINE
                    ),
                }
                stricter = plan_auto_overruled(ENGINE) if state.plan_auto else None
                refused = antigravity_plan.refuse_if_stricter(pending.request_id)
                if refused is not None:  # #1874, #1962: nothing to approve
                    card |= {"text": refused, "buttons": [], "decided": True}
                elif stricter is not None:
                    why = (
                        antigravity_plan.MODE_BEING_CHANGED
                        if stricter == arrival_mode.CHANGING
                        else antigravity_plan.NOT_AUTO_ANY_MORE
                    )
                    card["text"] += f"\n\n{why}"
                elif state.plan_auto and antigravity_plan.on_hold(pending):  # #1822
                    card["text"] += f"\n\n{antigravity_plan.NEWER_MESSAGE_FIRST}"
                elif state.plan_auto and state.ended_unread:
                    card["text"] += f"\n\n{antigravity_plan.LAST_MESSAGE_UNREAD}"
                elif state.plan_auto:
                    antigravity_plan.resolve(pending.request_id, "approve")
                    pending.extra["auto"] = True
                    card["text"] = antigravity_plan.card_text(
                        name, "approve_auto", engine=ENGINE
                    )
                    card["buttons"] = []
                    card["auto_approve"] = True
                    logger.info(
                        "codex.plan.auto_approved",
                        thread_id=state.thread_id,
                        request_id=pending.request_id,
                    )
                logger.info(
                    "codex.plan.card",
                    thread_id=state.thread_id,
                    request_id=pending.request_id,
                    auto="auto_approve" in card,
                    stricter=stricter,
                    refused=refused is not None,
                )
                usage[REVIEW_CARD_KEY] = card
        if REVIEW_CARD_KEY not in usage:
            card = self._async_question_card(state)
            if card is not None:
                usage[REVIEW_CARD_KEY] = card
        if state.superseded_cards:
            newer_plan = state.plan and state.plan_text  # #1935: not a question
            retired = antigravity_plan.retire(
                state.superseded_cards, "superseded" if newer_plan else "closed"
            )
            state.superseded_cards = []
            if retired:
                usage[RETIRED_CARDS_KEY] = retired
        return answer, usage or None

    @staticmethod
    def _async_question_card(state: AppServerRunState) -> dict[str, Any] | None:
        """#1688: option buttons for this turn's ``request_user_input_async``
        question (its text is already in the final, ``_answer``). Only one
        question with options gets a card; several, or free text, are
        answered by a typed reply. None when nobody can tap (cron/webhook)
        or Ask mode is off."""
        from ..utils import antigravity_plan
        from ..utils.paths import (
            get_run_channel_id,
            get_run_context,
            get_run_sender_id,
            get_run_thread_id,
        )

        if (
            not state.async_questions
            or not state.thread_id
            or state.unattended is not None
            or state.ask_questions is False
        ):
            return None
        questions = [
            q for item in state.async_questions for q in approvals.async_questions(item)
        ]
        first = questions[0] if len(questions) == 1 else {"options": [], "more": []}
        offered = [*(o["label"] for o in first["options"]), *first["more"]]
        options = offered[: antigravity_plan.QUESTION_MAX_OPTIONS]
        if not options:
            logger.info(
                "codex.app_server.async_question",
                questions=len(questions),
                card=False,
            )
            return None
        base = get_run_base_dir()
        pending = antigravity_plan.register(
            engine=ENGINE,
            conversation_id=state.thread_id,
            name=" ".join(first["question"].split()),
            channel_id=get_run_channel_id(),
            thread_id=get_run_thread_id(),
            context=get_run_context(),
            cwd=str(base) if base is not None else None,
            originator=get_run_sender_id(),
        )
        pending.extra["options"] = options
        pending.extra["more_options"] = len(offered) - len(options)  # #1712
        state.superseded_cards.extend(pending.extra.get("superseded", ()))
        logger.info(
            "codex.app_server.async_question",
            questions=1,
            card=True,
            options=len(offered),
            buttons=len(options),
            request_id=pending.request_id,
        )
        return {
            "id": pending.request_id,
            "text": antigravity_plan.plan_card_text(pending),
            "buttons": antigravity_plan.question_keyboard(pending.request_id, options),
        }

    def _on_response(
        self, msg: Response, *, state: AppServerRunState, resume: ResumeToken | None
    ) -> list[UntetherEvent]:
        if msg.method == "turn/steer":
            # #964: the steer's own answer; never the run's error.
            self._on_steer_response(msg, state)
            return []
        if msg.method == "turn/interrupt":
            # #964-3b: a live /cancel's interrupt; its turn/completed ends it.
            return []
        if msg.method == "thread/goal/set":
            paused, again = msg.error is None, state.goal_refused
            if state.goal_asked and (paused or not again):
                state.goal_notice = codex_reads.goal_notice(paused, state.goal_mode)
            state.goal_refused = not paused
            if paused:
                # It may be started again, and the chat switched again.
                state.goal_status, state.goal_asked = "paused", False
            else:  # asked again at its next turn, which is stopped
                logger.warning("codex.goal.pause_refused", error=msg.error.message)
            return []
        read = state.read_waits.pop(msg.id, None)  # type: ignore[arg-type]
        if read is not None:
            # §16 item 6: a follow-up's trust re-read, never the handshake's.
            read.result = msg.result
            read.error = msg.error.message if msg.error is not None else None
            read.done.set()
            return []
        if msg.id in state.followup_rids:
            # A follow-up's answer (turn/start, or thread/compact/start for
            # an injected /compact): never the run's error, never the turn id.
            state.followup_rids.discard(msg.id)  # type: ignore[arg-type]
            wait = state.pending_start
            if wait is not None and msg.id == wait.rid:
                return self._on_start_response(msg, state, wait)
            logger.info("codex.app_server.followup_late_answer", rid=msg.id)
            return []
        if msg.error is not None:
            if msg.method == "turn/start" and state.plan_unconfirmed:
                _PLAN_THREADS.discard(state.thread_id or "")
            # Codex's own text: the bridge matches "no rollout found" (#952).
            return [
                self._error(
                    state,
                    resume,
                    f"codex app-server {msg.method} failed: {msg.error.message}",
                )
            ]
        match msg.method:
            case "initialize":
                init = cas.decode_result("initialize", msg.result)
                logger.info(
                    "codex.app_server.initialized",
                    user_agent=init.user_agent,
                    experimental=state.experimental,
                )
                state.outbox.append(("notify", "initialized", {}))
                if (
                    state.check_trust
                    or state.reset
                    or (resume is not None and not _run_model())
                ):
                    state.outbox.append(("request", "config/read", {"cwd": state.cwd}))
                else:
                    self._open_thread(state, resume)
            case "config/read":
                if state.check_trust:
                    self._decide_sandbox(state, msg.result, resume=resume is not None)
                    state.spawn_trust = _trust_view(state.cwd, msg.result)
                state.config_model = _config_model(msg.result)
                state.config_effort = _config_str(msg.result, "model_reasoning_effort")
                self._open_thread(state, resume)
            case "thread/list":
                listed = cas.decode_result("thread/list", msg.result)
                if listed.data:
                    state.outbox.append(
                        (
                            "request",
                            "thread/resume",
                            self._resume_params(state, listed.data[0].id),
                        )
                    )
                else:
                    state.pending_rows.append(
                        self.note_event(_NO_EARLIER_SESSION_NOTE, state=state, ok=True)
                    )
                    state.outbox.append(
                        ("request", "thread/start", self._overrides(state))
                    )
            case "thread/start" | "thread/resume":
                return self._on_thread(
                    cas.decode_result(msg.method, msg.result), state=state
                )
            case "turn/start":
                started = cas.decode_result("turn/start", msg.result)
                state.turn_id = started.turn.id
                if state.reset and state.thread_id:
                    _PLAN_THREADS.discard(state.thread_id)  # D1: reset done
        return []

    @staticmethod
    def _on_steer_response(msg: Response, state: AppServerRunState) -> None:
        wait = state.steer_waits.pop(msg.id, None)  # type: ignore[arg-type]
        if wait is None:
            if msg.error is not None:  # e.g. #1882's, when the turn just ended
                logger.info("codex.app_server.steer_refused", reason=msg.error.message)
            return
        late = wait.command_uuid in state.late_steers
        state.late_steers.discard(wait.command_uuid)
        if msg.error is not None:
            wait.error = msg.error.message
            state.steer_texts.pop(wait.command_uuid, None)
        else:
            wait.accepted = True
            if late and state.steer_texts.pop(wait.command_uuid, None) is not None:
                # Accepted for a turn that was over: never read.
                state.unread_steers = {"command_uuids": [wait.command_uuid]}
        wait.done.set()

    def _on_start_response(
        self, msg: Response, state: AppServerRunState, wait: _StartWait
    ) -> list[UntetherEvent]:
        """§16 item 2: Codex's answer to a follow-up turn/start. It names the
        turn the text went into: a new one (its turn/started is, or was,
        attributed to the follow-up) or, through ``start_or_steer_turn``, a
        turn already running for someone else (absorbed: one row, no turn)."""
        rows: list[UntetherEvent] = []
        if wait.compact:
            # thread/compact/start answers ``{}``: its turn is the next one.
            if msg.error is not None:
                wait.error = msg.error.message
            else:
                wait.accepted = True
            _settle_start(state, wait)
            wait.done.set()
            return []
        turn = msg.result.get("turn") if isinstance(msg.result, dict) else None
        turn_id = turn.get("id") if isinstance(turn, dict) else None
        if (
            msg.error is None
            and isinstance(turn_id, str)
            and wait.turn_id not in (None, turn_id)
        ):
            # Review H2: the turn attributed to it wasn't its turn. That one
            # is Codex's own from here; the named turn is the follow-up's.
            logger.warning(
                "codex.app_server.followup_turn_mismatch",
                attributed=wait.turn_id,
                answered=turn_id,
            )
            if state.turn_open and state.turn_id == wait.turn_id:
                state.turn_reason, state.turn_command_uuid = "unknown", None
                self._stop_goal_turn(state, state.turn_id)
            wait.turn_id, wait.started = None, False
        if msg.error is not None or not isinstance(turn_id, str):
            wait.error = msg.error.message if msg.error else "no turn id"
        elif wait.turn_id is None and state.turn_open and state.turn_id == turn_id:
            wait.absorbed = True
            logger.info(
                "codex.app_server.followup_absorbed",
                turn_id=turn_id,
                command_uuid=wait.command_uuid,
            )
            state.note_seq += 1
            rows = state.factory.steer_received(
                action_id=f"codex.followup.{state.note_seq}",
                text=wait.text,
                command_uuid=wait.command_uuid,
            )
        else:
            wait.turn_id = turn_id
            wait.accepted = True
        _settle_start(state, wait)
        wait.done.set()
        return self._rows(state, rows)

    def _decide_sandbox(
        self, state: AppServerRunState, result: Any, *, resume: bool = False
    ) -> None:
        """Full auto omits ``sandbox`` (Codex's own setting), and Ask me /
        Auto-review send ``workspace-write``, only where Codex's selected
        ``[projects]`` entry is ``trusted`` (DEC-7, P1, D1, #1408, #1581): a
        writable sandbox where it has no ``trust_level`` (or there is none)
        saves the project as trusted, and ``untrusted`` stays read-only."""
        config = result.get("config") if isinstance(result, dict) else None
        config = config if isinstance(config, dict) else {}
        sandbox_mode = config.get("sandbox_mode")
        notes = {}
        if state.sandbox is None and sandbox_mode == "read-only":
            notes["codex.configured_read_only"] = _CONFIGURED_READ_ONLY_NOTE
        # Resolved here, right before the sandbox goes out, to keep the
        # window before Codex's own lookup small (#1408).
        state.repo_root = git_repo_root(Path(state.cwd))
        entry = selected_project_entry(
            config.get("projects"), state.cwd, state.repo_root
        )
        # Codex saves trust where the selected entry has no trust_level, and a
        # project the user declined (`untrusted`) stays read-only too (#1581).
        if isinstance(entry, dict) and entry.get("trust_level") == "trusted":
            if state.sandbox is None and resume:
                # #965 / #1521: an omitted sandbox on resume keeps the thread's
                # saved one (a plan, Safe or Ask before writes turn's
                # read-only), so Full auto resumes name Codex's own default:
                # the config's, else a trusted project's.
                state.sandbox = sandbox_mode or "workspace-write"
            self._read_only_rows(state, notes, resume=resume)
            return
        wanted = state.sandbox or sandbox_mode
        state.sandbox = "read-only"
        logger.info(
            "codex.app_server.untrusted_read_only",
            cwd=state.cwd,
            repo_root=state.repo_root,
            sandbox_mode=sandbox_mode,
            mode_sandbox=wanted,
        )
        if not notes:  # #1919: whatever the config says, or doesn't
            notes["codex.untrusted_read_only"] = (
                _UNTRUSTED_WORKTREE_NOTE
                if linked_worktree_root(Path(state.cwd))
                else _UNTRUSTED_READ_ONLY_NOTE
            )
        if state.tier.reviewer != "user":
            # #1675: Codex's reviewer approves sandbox escalations by itself,
            # which would let a declined project be written with nobody asked.
            state.tier = replace(state.tier, reviewer="user")
            notes["codex.untrusted_reviewer"] = _UNTRUSTED_REVIEWER_NOTE
        self._read_only_rows(state, notes, resume=resume)

    @staticmethod
    def _read_only_rows(
        state: AppServerRunState, notes: dict[str, str], *, resume: bool
    ) -> None:
        """⚠️ rows. Where Codex can't ask either, a new session's final repeats
        them (#1919)."""
        if state.tier.approval_policy == "never" and not resume:
            state.session_notes.extend(notes.values())
        for action_id, title in notes.items():
            state.pending_rows.append(
                state.factory.action_completed(
                    action_id=action_id,
                    kind="warning",
                    title=title,
                    ok=True,
                    level="warning",
                )
            )

    def _overrides(self, state: AppServerRunState) -> dict[str, Any]:
        """Sent on every thread/start and thread/resume: resume restores the
        thread's saved settings, so anything omitted is inherited."""
        params: dict[str, Any] = {
            "cwd": state.cwd,
            "approvalPolicy": state.tier.approval_policy,
            "approvalsReviewer": state.tier.reviewer,
        }
        if state.sandbox is not None:
            params["sandbox"] = state.sandbox
        model = _run_model() or state.config_model
        if model:
            params["model"] = model
        # #423: validated by Codex; on resume too, or the thread keeps its own.
        run_options = get_run_options()
        if run_options is not None and run_options.web_search is not None:
            params["config"] = {
                "web_search": "live" if run_options.web_search else "disabled"
            }
        return params

    def _resume_params(
        self, state: AppServerRunState, thread_id: str
    ) -> dict[str, Any]:
        # ``excludeTurns`` (stable, 0.169.0+): Untether never reads the
        # history, and full hydration draws a deprecationNotice (#962 QA).
        return {"threadId": thread_id, "excludeTurns": True, **self._overrides(state)}

    def _open_thread(
        self, state: AppServerRunState, resume: ResumeToken | None
    ) -> None:
        if resume is None:
            state.outbox.append(("request", "thread/start", self._overrides(state)))
        elif resume.is_continue:
            state.outbox.append(
                (
                    "request",
                    "thread/list",
                    {
                        "cwd": state.cwd,
                        "sourceKinds": list(CONTINUE_SOURCE_KINDS),
                        "sortKey": "updated_at",
                        "sortDirection": "desc",
                        "limit": 1,
                        "archived": False,
                    },
                )
            )
        else:
            state.outbox.append(
                ("request", "thread/resume", self._resume_params(state, resume.value))
            )

    def _on_thread(
        self, result: cas.ThreadOpenResult, *, state: AppServerRunState
    ) -> list[UntetherEvent]:
        state.thread_id = result.thread.id
        self._retire_plan_cards(state)
        _RUNS_BY_THREAD[result.thread.id] = state  # #964 steer target
        if state.unattended is None and state.peer is not None:
            # #963: from here an approval request becomes a card.
            state.cards = approvals.CodexApprovals(
                session_key=f"{ENGINE}:{result.thread.id}", peer=state.peer
            )
            approvals._RUNS[state.cards.session_key] = state.cards
        run_options = get_run_options()
        meta: dict[str, Any] = {"model": result.model or result.thread.model or "codex"}
        state.model = meta["model"]
        if run_options is not None and run_options.reasoning:
            meta["effort"] = run_options.reasoning
        if state.tier.label is not None:
            meta["permissionMode"] = state.tier.label
        token = ResumeToken(engine=ENGINE, value=result.thread.id)
        events: list[UntetherEvent] = [
            state.factory.started(token, title=self.session_title, meta=meta)
        ]
        events.extend(state.pending_rows)
        state.pending_rows.clear()
        events.extend(self._echo_check(result, state=state))
        events.extend(self._mode_echo_check(result, state=state))
        if state.manual_compact:
            # #964: Codex's own compaction (stable), not the text as a prompt.
            logger.info("codex.app_server.compact_started", thread_id=result.thread.id)
            state.outbox.append(
                ("request", "thread/compact/start", {"threadId": result.thread.id})
            )
            return events
        turn: dict[str, Any] = {
            "threadId": result.thread.id,
            "input": [{"type": "text", "text": state.prompt}],
            "turnTrigger": "untether",
        }
        if run_options is not None and run_options.reasoning:
            turn["effort"] = run_options.reasoning
        if state.plan:
            turn["collaborationMode"] = _collab_mode(state, "plan")
            # Before the answer, which a /cancel or a crash can take with it.
            # #1912: taken back if Codex refuses the turn.
            echo = getattr(result, "collaboration_mode", None)
            planning = isinstance(echo, dict) and echo.get("mode") == "plan"
            state.plan_unconfirmed = (
                not planning and result.thread.id not in _PLAN_THREADS
            )
            _PLAN_THREADS.add(result.thread.id)
        elif state.reset:
            turn["collaborationMode"] = _collab_mode(state, "default")
            logger.info("codex.app_server.plan_mode_reset", thread_id=result.thread.id)
        state.outbox.append(("request", "turn/start", turn))
        return events

    def _mode_echo_check(
        self, result: cas.ThreadOpenResult, *, state: AppServerRunState
    ) -> list[UntetherEvent]:
        """#965 D1 fallback: a stable resume of a thread still in Plan mode
        (the marker was lost) runs this turn as a plan turn, and only an
        experimental connection can switch it back. Say so once, and mark
        the thread so the next run resets it. Reads ``mode`` only."""
        echo = getattr(result, "collaboration_mode", None)
        if not isinstance(echo, dict) or echo.get("mode") != "plan":
            return []
        thread_id = result.thread.id
        if state.experimental:
            return []  # a plan turn, or the reset this turn already sends
        _PLAN_THREADS.add(thread_id)
        logger.warning("codex.app_server.plan_mode_stuck", thread_id=thread_id)
        return [
            state.factory.action_completed(
                action_id="codex.plan_mode_stuck",
                kind="warning",
                title=_PLAN_STUCK_NOTE,
                ok=True,
                level="warning",
            )
        ]

    def _echo_check(
        self, result: cas.ThreadOpenResult, *, state: AppServerRunState
    ) -> list[UntetherEvent]:
        """Requested vs effective, on the stable echo fields only."""
        requested: dict[str, Any] = {
            "approvalPolicy": state.tier.approval_policy,
            "approvalsReviewer": state.tier.reviewer,
        }
        if state.sandbox is not None:
            requested["sandbox"] = state.sandbox
        effective = {
            "approvalPolicy": result.approval_policy,
            "approvalsReviewer": result.approvals_reviewer,
            "sandbox": sandbox_policy_mode(result.sandbox),
        }
        # #1412: name the config.web_search sent too; Codex doesn't echo it,
        # so it stays out of the mismatch check below.
        logged = dict(requested)
        run_options = get_run_options()
        if run_options is not None and run_options.web_search is not None:
            logged["web_search"] = "live" if run_options.web_search else "disabled"
        logger.info(
            "codex.app_server.permissions", requested=logged, effective=effective
        )
        mismatched = sorted(k for k, v in requested.items() if effective[k] != v)
        if not mismatched:
            return []
        logger.warning(
            "codex.permission_mode.mismatch",
            fields=mismatched,
            requested={k: requested[k] for k in mismatched},
            effective={k: effective[k] for k in mismatched},
        )
        detail = ", ".join(
            f"{k} {effective[k]!s} (asked {requested[k]})" for k in mismatched
        )
        return [
            state.factory.action_completed(
                action_id="codex.permission_mismatch",
                kind="warning",
                title=(
                    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} Codex is running with"
                    f" different permissions than Untether asked for: {detail}"
                ),
                ok=True,
                level="warning",
            )
        ]

    def _on_notification(
        self,
        msg: Notification,
        *,
        state: AppServerRunState,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
    ) -> list[UntetherEvent]:
        if msg.method in cas.DICT_NOTIFICATIONS:
            return self._review_rows(msg, state)  # #963 Auto-review
        if msg.method == cas.SETTINGS_NOTIFICATION:
            self._on_thread_settings(msg.params, state)
            return []
        if msg.method in ("thread/goal/updated", "thread/goal/cleared"):
            self._note_goal(msg, state)
            return []
        if msg.method not in cas.NOTIFICATION_TYPES:
            if msg.method not in state.seen_unknown:
                state.seen_unknown.add(msg.method)
                logger.debug("codex.app_server.notification_ignored", method=msg.method)
            return []
        try:
            params = cas.decode_notification(msg.method, msg.params)
        except msgspec.ValidationError as exc:
            logger.warning(
                "codex.app_server.bad_notification", method=msg.method, error=str(exc)
            )
            if msg.method == "turn/completed":
                return [
                    self._error(
                        state,
                        resume,
                        "codex app-server sent an unreadable turn/completed",
                    )
                ]
            return []
        if isinstance(params, cas.ItemParams | cas.PatchUpdatedParams):
            self._cache_file_change(state, msg.method, params)  # #963, any thread
        if (
            isinstance(params, cas.TurnParams | cas.TokenUsageUpdatedParams)
            and params.thread_id != state.thread_id
        ):
            return []  # a sub-agent thread's turn or usage, not this run's
        if (
            isinstance(params, cas.ItemParams | cas.ErrorParams)
            and params.thread_id
            and params.thread_id != state.thread_id
        ):
            return []  # a sub-agent thread's item or error
        match msg.method:
            case "turn/started":
                return self._on_turn_started(params.turn, state=state)
            case "thread/status/changed":
                return self._on_thread_status(params, state=state)
            case "item/started":
                if params.item.get("type") == "userMessage":
                    return self._steer_received(params.item, state=state)
                return self._item_rows("started", params.item, state=state)
            case "item/completed":
                return self._item_rows(
                    "completed", params.item, state=state, turn_id=params.turn_id
                )
            case "error":
                return self._error_row(params, state=state)
            case "warning":
                return self._warning_rows(state, msg.method, params.message)
            case "configWarning" | "deprecationNotice":
                return self._warning_rows(state, msg.method, params.summary)
            case "serverRequest/resolved":
                return self._on_request_resolved(params, state)
            case "guardianWarning":
                return self._warning_rows(state, msg.method, params.message)
            case "thread/tokenUsage/updated":
                return self._on_token_usage(params.token_usage, state=state)
            case "account/rateLimits/updated":
                # #966: feeds the quota footer (sparse; merged, never cleared).
                codex_reads.merge_push(self.codex_cmd, msg.params)
            case "model/rerouted":
                return self._on_rerouted(params, state=state)
            case "turn/plan/updated":
                return self._plan_checklist(params, state=state)
            case "turn/completed":
                return self._on_turn_completed(
                    params.turn, state=state, resume=resume, found_session=found_session
                )
        return []

    @staticmethod
    def _pause_goal_soon(state: AppServerRunState, mode: str | None) -> None:
        state.goal_asked, state.goal_mode = True, mode
        state.outbox.append(("request", *codex_reads.goal_pause(state.thread_id or "")))

    def _stop_goal_turn(self, state: AppServerRunState, turn_id: str) -> None:
        """#1981: a turn of the goal's that began after the switch to a stricter
        mode (or after Stop), in the mode of before."""
        if state.goal_turn_late is None:
            return
        (mode,) = state.goal_turn_late
        if state.goal_status == "active":
            self._pause_goal_soon(state, mode)
        state.goal_stopped_turn = turn_id, mode
        params = {"threadId": state.thread_id, "turnId": turn_id}
        state.outbox.append(("request", "turn/interrupt", params))

    def _on_turn_started(
        self, turn: cas.Turn, *, state: AppServerRunState
    ) -> list[UntetherEvent]:
        """Opens the main thread's turn and resets turn-local state (§16
        item 5). In a live run every turn after the first is a TurnEvent
        segment: ``followup`` with its message's ``command_uuid`` when it is
        the written follow-up's turn (the answer can come before or after
        this, P9), else ``unknown`` (a turn Codex started itself, Δ D43)."""
        state.turn_id = turn.id
        state.turn_open = True
        state.turn_agent_messages.clear()
        state.plan_text = None
        state.async_questions.clear()
        state.card_stop = False
        if not (state.live_mode and state.completed_turns):
            return []
        self._retire_plan_cards(state)
        state.ctx_emitted = None  # re-show % ctx for this turn
        state.compactions = 0  # per turn: else later turns log "auto" (#964)
        state.idle_since = None
        wait = state.pending_start
        reason, command_uuid = "unknown", None
        started_ago_s: float | None = None
        state.turn_compact = False
        # A turn that starts while the follow-up is still unwritten is
        # Codex's own (review H2); the answer reconciles the rest.
        if wait is not None and wait.sent and wait.turn_id in (None, turn.id):
            wait.turn_id, wait.started = turn.id, True
            reason, command_uuid = "followup", wait.command_uuid
            # #1425 (#815 parity): the reader can pause while the bridge
            # delivers the previous final, so this event may be read long
            # after the turn began: time it from the write.
            started_ago_s = max(0.0, time.monotonic() - wait.at)
            state.turn_compact = wait.compact
            _settle_start(state, wait)
        state.turn_reason, state.turn_command_uuid = reason, command_uuid
        mode = stricter_mode_now(state.spawn_options)
        late = state.goal_status == "active" and (mode or state.goal_asked)
        state.goal_turn_late = (mode or state.goal_mode,) if late else None
        if reason == "unknown":
            self._stop_goal_turn(state, turn.id)
        logger.info(
            "codex.app_server.turn_started",
            turn=state.completed_turns + 1,
            turn_id=turn.id,
            reason=reason,
            command_uuid=command_uuid,
        )
        return [
            state.factory.turn_started(
                turn=state.completed_turns + 1,
                reason=reason,  # type: ignore[arg-type]
                command_uuid=command_uuid,
                # #1791: Codex's own turn (a goal) goes on from the turn before
                # it, so it replies to that turn's message.
                detail={"origin_turn": state.completed_turns}
                if reason == "unknown"
                else None,
                started_ago_s=started_ago_s,
            )
        ]

    def _turn_completed_event(
        self,
        state: AppServerRunState,
        *,
        ok: bool,
        answer: str,
        error: str | None = None,
        usage: dict[str, Any] | None = None,
    ) -> UntetherEvent:
        """A later turn's closing TurnEvent; the turn is over."""
        state.turn_open = False
        state.completed_turns += 1
        command_uuid = state.turn_command_uuid
        state.turn_command_uuid = None
        return state.factory.turn_completed(
            turn=state.completed_turns,
            ok=ok,
            answer=answer,
            reason=state.turn_reason,  # type: ignore[arg-type]
            error=error,
            usage=self._run_usage(state, usage, ok=ok),
            command_uuid=command_uuid,
        )

    def _on_thread_status(
        self, params: cas.ThreadStatusChangedParams, *, state: AppServerRunState
    ) -> list[UntetherEvent]:
        """#1412 item 1: ``active{activeFlags}`` (``waitingOnApproval`` /
        ``waitingOnUserInput``) on any thread, sub-agents included, means
        Codex is waiting on the user; any other status clears it. Probe
        1412-1 (0.171.0): the flag arrives just before the approval request
        and clears once it is answered."""
        status = params.status
        kind = status.get("type")
        flags = status.get("activeFlags") if kind == "active" else None
        if isinstance(flags, list) and flags:
            state.waiting[params.thread_id] = tuple(str(f) for f in flags)
        else:
            state.waiting.pop(params.thread_id, None)
        if kind == "systemError" and params.thread_id == state.thread_id:
            logger.warning("codex.app_server.system_error", thread_id=state.thread_id)
            return self._warning_rows(
                state, "thread/status/changed", _SYSTEM_ERROR_NOTE
            )
        return []

    def _steer_received(
        self, item: dict[str, Any], *, state: AppServerRunState
    ) -> list[UntetherEvent]:
        """#964: Codex echoes a steer as a ``userMessage`` whose ``clientId``
        is the steer's ``clientUserMessageId`` (P-S1). The row's
        ``absorbed_command_uuid`` drops its reply anchor: the answer is this
        turn's answer."""
        command_uuid = item.get("clientId")
        if not isinstance(command_uuid, str):
            return []
        text = state.steer_texts.pop(command_uuid, None)
        if text is None:
            return []
        logger.info(
            "codex.app_server.steer_delivered",
            thread_id=state.thread_id,
            command_uuid=command_uuid,
        )
        closed, from_card = self._question_answered(state, command_uuid)
        if from_card:
            return closed
        state.note_seq += 1
        return closed + state.factory.steer_received(
            action_id=f"codex.steer.{state.note_seq}",
            text=text,
            command_uuid=command_uuid,
        )

    def _question_answered(
        self, state: AppServerRunState, steer_uuid: str
    ) -> tuple[list[UntetherEvent], bool]:
        """#1850: Codex has read the steer that answers an async question, so
        its card closes and the final doesn't ask again. Also whether the
        answer came from the card (no ``↪️ steer received`` row then)."""
        cards = state.cards
        for request_id, pending in cards.pending.items() if cards else ():
            if steer_uuid not in pending.steer_uuids:
                continue
            from_card = steer_uuid == pending.answer_uuid
            if pending.answer is None:
                withdraw(request_id)  # ``/steer <answer>``
            pending.answer, pending.read_uuid = "answered", steer_uuid
            state.answer_steers |= {
                u: u == pending.answer_uuid for u in pending.steer_uuids
            }
            del cards.pending[request_id]
            cards.by_rpc.pop(pending.rpc_id, None)
            state.async_questions = [
                q for q in state.async_questions if q.id != pending.rpc_id
            ]
            return [self._close_card(state, request_id, pending)], from_card
        return [], False

    @staticmethod
    def _on_thread_settings(params: Any, state: AppServerRunState) -> None:
        """#965: ``thread/settings/updated`` echoes Codex's whole mode
        template in ``developer_instructions``: read ``collaborationMode.mode``
        and nothing else, and never log the params."""
        if not isinstance(params, dict) or params.get("threadId") != state.thread_id:
            return
        settings = params.get("threadSettings")
        collab = (
            settings.get("collaborationMode") if isinstance(settings, dict) else None
        )
        mode = collab.get("mode") if isinstance(collab, dict) else None
        if not isinstance(mode, str):
            return
        logger.info(
            "codex.app_server.thread_settings", thread_id=state.thread_id, mode=mode
        )
        if mode == "plan" and state.thread_id:
            state.plan_unconfirmed = False
            _PLAN_THREADS.add(state.thread_id)

    def _plan_checklist(
        self, params: cas.TurnPlanUpdatedParams, *, state: AppServerRunState
    ) -> list[UntetherEvent]:
        """#965 D6: Codex's ``update_plan`` checklist as one row per turn,
        replaced on each update. Model-dependent (P7: not emitted on
        ``gpt-6.1-sol``)."""
        if params.thread_id != state.thread_id:
            return []
        steps = [
            f"{_PLAN_STEP_MARKS.get(str(p.get('status')), '·')} {p.get('step')}"
            for p in params.plan
            if isinstance(p, dict) and p.get("step")
        ]
        title = "\N{CLIPBOARD} Plan"
        if steps:
            title += ": " + "; ".join(steps)
        row = state.factory.action_completed(
            action_id=f"codex.plan.{params.turn_id or state.turn_id}",
            kind="note",
            title=title,
            detail={"explanation": params.explanation, "steps": params.plan},
            ok=True,
        )
        return self._rows(state, [row])

    def _on_rerouted(
        self, params: cas.ModelReroutedParams, *, state: AppServerRunState
    ) -> list[UntetherEvent]:
        """#846: Codex ran another model than it echoed on thread/start; the
        footer shows the one that actually ran (supplementary started meta)."""
        if params.thread_id != state.thread_id or not params.to_model:
            return []
        logger.info(
            "codex.app_server.model_rerouted",
            from_model=params.from_model,
            to_model=params.to_model,
            reason=params.reason,
        )
        state.model = params.to_model
        token = ResumeToken(engine=ENGINE, value=params.thread_id)
        row = state.factory.started(
            token, title=self.session_title, meta={"model": params.to_model}
        )
        return self._rows(state, [row])

    def _on_token_usage(
        self, usage: cas.ThreadTokenUsage, *, state: AppServerRunState
    ) -> list[UntetherEvent]:
        """#832: the header's ``N% ctx`` from this update's ``last`` (one
        model request) and its own window; ``total`` is thread-cumulative
        and kept for the footer. The telemetry action goes out only when
        (pct, window) changes."""
        state.tokens = usage.total
        state.tokens_unreported = True
        window = usage.model_context_window
        if not window or window <= 0:
            return []
        used = usage.last.total_tokens
        pct = context_pct(used, window)  # half up, clamped to 100, as the other engines
        state.context = (pct, used, window)
        if state.ctx_emitted == (pct, window):
            return []
        state.ctx_emitted = (pct, window)
        row = state.factory.action_updated(
            action_id=_CONTEXT_ACTION_ID,
            kind="telemetry",
            title="context",
            detail={
                "context_pct": pct,
                "context_used": used,
                "context_window": window,
                "model": state.model,
            },
        )
        return self._rows(state, [row])

    def _error_row(
        self, params: cas.ErrorParams, *, state: AppServerRunState
    ) -> list[UntetherEvent]:
        """``error`` mid-turn. ``willRetry``: exec's reconnect row. Otherwise
        a failed note, as exec shows its ``error`` line; turn/completed
        carries the error that ends the run."""
        message = params.error.message
        if not params.will_retry:
            return self._rows(state, [self.note_event(message, state=state, ok=False)])
        reconnect = _parse_reconnect_message(message)
        if reconnect is not None:
            attempt, max_attempts = reconnect
            phase: ActionPhase = "started" if attempt <= 1 else "updated"
            detail: dict[str, Any] = {"attempt": attempt, "max": max_attempts}
        else:
            phase = "updated" if state.retry_seen else "started"
            detail = {}
        state.retry_seen = True
        code = codex_error_code(params.error.codex_error_info)
        if code:
            detail["codex_error_info"] = code
        row = state.factory.action(
            phase=phase,
            action_id="codex.reconnect",
            kind="note",
            title=redact_url_secrets(message),
            detail=detail,
            level="info",
        )
        return self._rows(state, [row])

    def _on_turn_completed(
        self,
        turn: cas.Turn,
        *,
        state: AppServerRunState,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
    ) -> list[UntetherEvent]:
        if turn.id and state.turn_id and turn.id != state.turn_id:
            # §16 item 3/5: an earlier turn's late completion never ends (or
            # retires the cards of) the current one.
            logger.info("codex.app_server.stale_turn_completed", turn_id=turn.id)
            return []
        state.saw_result = True  # sub-agent turns are filtered out upstream
        self._note_unread_steers(turn, state)
        cards = self._retire_cards(state, turn.id)  # #963: none keep buttons
        state.live_wakeups.clear()
        if state.live_mode and state.completed_turns:
            return [*cards, *self._later_turn_completed(turn, state)]
        state.turn_open = False
        state.completed_turns += 1
        if turn.status == "completed":
            usage = None
            if state.manual_compact:
                # #964: the bridge answers "🗜️ Context compacted" for this.
                # No token figures: an excludeTurns resume replays no usage,
                # and the compact turn's ``last`` is the compaction request.
                usage = {
                    "compaction": {
                        "count": state.compactions,
                        "trigger": "manual",
                        "manual_success": True,
                    }
                }
            answer, plan_usage = self._plan_outcome(state, self._answer(state))
            if plan_usage:
                usage = {**(usage or {}), **plan_usage}
            return [
                *cards,
                state.factory.completed_ok(
                    answer=answer,
                    resume=found_session or resume,
                    usage=self._run_usage(state, usage),
                ),
            ]
        rows = cards + self._close_open_items(
            state, "cancelled" if turn.status == "interrupted" else "failed"
        )
        error = (turn.error.message if turn.error else "") or (
            f"Codex turn {turn.status}"
        )
        if state.card_stop and turn.status == "interrupted":
            error = _STOPPED_BY_CARD
        code = codex_error_code(turn.error.codex_error_info) if turn.error else None
        usage: dict[str, Any] | None = {"codex_error_info": code} if code else None
        if usage is not None and code == "usageLimitExceeded":
            # #966: the hint names the reset, from this run's pushes or the cache.
            cached = codex_reads.peek_usage(self.codex_cmd)
            resets_at = codex_reads.limit_resets_at(cached) if cached else None
            if resets_at:
                usage["codex_resets_at"] = resets_at
        if error == _STOPPED_BY_CARD:
            # #1196: a deliberate stop, so the card gets no "send again" fallback.
            usage = {**(usage or {}), "user_stopped": True}
        return [*rows, self._error(state, resume, error, usage)]

    @staticmethod
    def _note_unread_steers(turn: cas.Turn, state: AppServerRunState) -> None:
        """#1876: steers Codex took but hadn't read (no echo) when the turn
        stopped: it drops them, so the bridge says so now, not when the session
        closes. An answer to a question also when the turn completed: its final
        asks again."""
        state.ended_unread = bool(state.steer_texts) or any(
            # an answer on its way to the writer
            p.method == approvals.ASYNC_QUESTION and p.answer is not None
            for p in (state.cards.pending.values() if state.cards else ())
        )
        closed, state.answer_steers = state.answer_steers, {}
        if state.interrupted_turn == turn.id:
            return  # /cancel, /new, time limit: the session's end says it
        undecided = {w.command_uuid for w in state.steer_waits.values()}
        # steer id -> whether it came from the question's card
        answers = closed | {
            u: u == p.answer_uuid
            for p in (state.cards.pending.values() if state.cards else ())
            for u in p.steer_uuids
        }
        state.late_steers = undecided.intersection(state.steer_texts)
        unread = [
            u
            for u in state.steer_texts
            if u not in undecided and (u in answers or turn.status != "completed")
        ]
        if not unread:
            return
        for command_uuid in unread:
            del state.steer_texts[command_uuid]
        state.unread_steers = {
            "command_uuids": unread,
            "answers": [u for u in unread if answers.get(u)],
        }

    def _later_turn_completed(
        self, turn: cas.Turn, state: AppServerRunState
    ) -> list[UntetherEvent]:
        """A live run's later turn: its TurnEvent (never a CompletedEvent)."""
        answer = self._answer(state)
        if turn.status == "completed":
            usage = None
            if state.turn_compact:
                # #964-3b: an injected /compact; the bridge answers
                # "🗜️ Context compacted" for it, as for a /compact run.
                usage = {"compaction": {"trigger": "manual", "manual_success": True}}
            answer, plan_usage = self._plan_outcome(state, answer)
            if plan_usage:
                usage = {**(usage or {}), **plan_usage}
            return [
                self._turn_completed_event(state, ok=True, answer=answer, usage=usage)
            ]
        rows = self._close_open_items(
            state, "cancelled" if turn.status == "interrupted" else "failed"
        )
        error = (turn.error.message if turn.error else "") or (
            f"Codex turn {turn.status}"
        )
        if state.card_stop and turn.status == "interrupted":
            error = _STOPPED_BY_CARD
        stopped = state.goal_stopped_turn
        if stopped is not None and stopped[0] == turn.id:
            error = (
                f"\N{OCTAGONAL SIGN} Stopped: this chat is in {stopped[1]} now."
                if stopped[1]
                else _STOPPED_BY_CARD
            )
        else:
            stopped = None
        code = codex_error_code(turn.error.codex_error_info) if turn.error else None
        usage = {"codex_error_info": code} if code else None
        if stopped or error == _STOPPED_BY_CARD:
            # #1443: as on the first turn — a deliberate stop, no "send again".
            usage = {**(usage or {}), "user_stopped": True}
        return [
            *rows,
            self._turn_completed_event(
                state, ok=False, answer=answer, error=error, usage=usage
            ),
        ]

    # --- process end -----------------------------------------------------------

    def process_error_events(
        self,
        rc: int,
        *,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
        state: AppServerRunState,
        stderr_lines: list[str] | None = None,
    ) -> list[UntetherEvent]:
        if state.stopped is not None:
            return [self._error(state, found_session or resume, state.stopped)]
        return super().process_error_events(
            rc,
            resume=resume,
            found_session=found_session,
            state=state,
            stderr_lines=stderr_lines,
        )

    def stream_end_events(
        self,
        *,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
        state: AppServerRunState,
        stderr_lines: list[str] | None = None,
    ) -> list[UntetherEvent]:
        # The exec version reports success whenever a session id exists; here
        # only turn/completed ends a run well.
        error = state.stopped or _EXITED_EARLY
        logger.warning("codex.app_server.stream_end", error=error)
        return [self._error(state, found_session or resume, error)]


# --- steer target (#964; ``live_sessions.steer_backend``) ---------------------


class _CodexSteer:
    """Steer into a running app-server turn with ``turn/steer`` (stable).

    A steer-only target until live sessions (964-3): it writes into the
    per-run process while its turn runs. Codex folds the text in at its next
    model call (P6) and rejects it when the turn can't take one; those
    rejections fall back to the queue."""

    engine = ENGINE
    display_name = "Codex"
    log_ns = ENGINE

    @property
    def supports_steer(self) -> bool:
        return APP_SERVER_ACTIVE

    def get(self, session_id: str) -> AppServerRunState | None:
        state = _RUNS_BY_THREAD.get(session_id)
        if (
            state is None
            or state.closing
            or state.steer_closed
            or state.stopped is not None
            or not state.turn_open
            or state.turn_id is None
            or state.peer is None
            or state.peer.closed_reason is not None
        ):
            return None
        return state

    async def steer(self, session_id: str, text: str, **kwargs: Any) -> str:
        """``steered``: Codex took it, or it was sent and never answered
        (never queued twice, §16 item 1). ``window_closed``: no running turn,
        not sent, or Codex refused it (the caller queues it)."""
        state = self.get(session_id)
        if state is None or state.peer is None:
            return "window_closed"
        command_uuid = str(kwargs.get("command_uuid") or "")
        guard: Callable[[], bool] | None = kwargs.get("guard")
        wait = _SteerWait(command_uuid=command_uuid)
        rids: list[int] = []

        def register(rid: int) -> None:
            rids.append(rid)
            state.steer_waits[rid] = wait
            state.steer_texts[command_uuid] = text

        def window_open() -> bool:
            # Re-checked under the writer lock: a /cancel that closed the
            # window while this waited for the writer stops it (#775), and so
            # does ``guard`` (an answer: #1850).
            # ``guard`` first: its caller also needs to know why.
            return (guard is None or guard()) and not (
                state.closing or state.steer_closed
            )

        approvals.note_question_steer(
            state.cards, command_uuid, kwargs.get("known_questions")
        )
        params = {
            "threadId": session_id,
            "expectedTurnId": state.turn_id,
            "input": [{"type": "text", "text": text}],
            "clientUserMessageId": command_uuid,
        }
        try:
            await state.peer.submit(
                "turn/steer", params, before_send=register, guard=window_open
            )
        except CodexRpcClosed:
            state.steer_texts.pop(command_uuid, None)
            for rid in rids:
                state.steer_waits.pop(rid, None)
            logger.info("codex.app_server.steer_unsent", command_uuid=command_uuid)
            return "window_closed"
        except CodexRpcWriteTimeout:
            pass  # part of it may have gone out: unconfirmed, below
        else:
            wait.sent = True
        with anyio.move_on_after(STEER_RESPONSE_S):
            await wait.done.wait()
        if wait.accepted:
            logger.info(
                "codex.app_server.steer_accepted",
                thread_id=session_id,
                turn_id=params["expectedTurnId"],
                command_uuid=command_uuid,
            )
            return "steered"
        if wait.error is not None:
            logger.info(
                "codex.app_server.steer_refused",
                thread_id=session_id,
                command_uuid=command_uuid,
                reason=wait.error,
            )
            return "window_closed"
        logger.warning(
            "codex.app_server.steer_unconfirmed",
            thread_id=session_id,
            command_uuid=command_uuid,
            sent=wait.sent,
        )
        return "steered"


STEER_BACKEND = _CodexSteer()


async def start_followup(
    state: AppServerRunState, text: str, *, command_uuid: str, compact: bool = False
) -> str:
    """#964-3a: a follow-up ``turn/start`` on a live run's idle thread
    (964-3b's ``inject_when_idle`` calls it under the session lock).

    Only the thread and the text: the thread keeps the approval policy,
    sandbox and model ``thread/start|resume`` set (§5.4). Outcomes:
    ``started`` (its turn is, or will be, the follow-up's TurnEvent),
    ``absorbed`` (Codex put it into a turn already running), ``busy`` (a turn
    is open or another start is in flight; nothing written), ``closed`` /
    ``unsent`` (not written), ``refused`` (Codex said no), ``unconfirmed``
    (sent, never answered: treat as written, never send it twice).

    ``compact`` (#964-3b, an injected bare ``/compact``): Codex's native
    ``thread/compact/start`` in place of ``turn/start``; its turn is the
    follow-up's like any other."""
    peer = state.peer
    if (
        not state.live_mode
        or state.closing
        or state.stopped is not None
        or peer is None
        or peer.closed_reason is not None
    ):
        return "closed"
    if state.turn_open or _expire_stale_start(state):
        return "busy"
    from ..utils.antigravity_plan import run_starting

    # #1822: no plan card can be approved while this is on its way. They close
    # when its turn starts; if it never does, they work again.
    with run_starting(ResumeToken(engine=ENGINE, value=state.thread_id or ""), None):
        outcome, wait = await _submit_followup(
            state, peer, text, command_uuid=command_uuid, compact=compact
        )
        if outcome in ("started", "unconfirmed") and not wait.started:
            CodexAppServerRunner._retire_plan_cards(state)
    return outcome


async def _submit_followup(
    state: AppServerRunState,
    peer: CodexRpcPeer,
    text: str,
    *,
    command_uuid: str,
    compact: bool,
) -> tuple[str, _StartWait]:
    wait = _StartWait(command_uuid=command_uuid, text=text, compact=compact)

    def register(rid: int) -> None:
        # Before the write, with no await since the checks above.
        wait.rid = rid
        state.pending_start = wait
        state.followup_rids.add(rid)

    def written(_rid: int) -> None:
        # Only from here can a turn/started be this follow-up's (review H2).
        wait.sent = True

    method, params = (
        "turn/start",
        {
            "threadId": state.thread_id,
            "input": [{"type": "text", "text": text}],
            "clientUserMessageId": command_uuid,
        },
    )
    if compact:
        method, params = "thread/compact/start", {"threadId": state.thread_id}
    elif state.plan:
        params["collaborationMode"] = _collab_mode(state, "plan")  # #965
    try:
        await peer.submit(method, params, before_send=register, after_send=written)
    except CodexRpcClosed:
        if state.pending_start is wait:
            state.pending_start = None
        logger.info("codex.app_server.followup_unsent", command_uuid=command_uuid)
        return "unsent", wait
    except CodexRpcWriteTimeout:
        pass  # part of it may have gone out: unconfirmed, below
    with anyio.move_on_after(FOLLOWUP_RESPONSE_S):
        await wait.done.wait()
    if wait.absorbed:
        return "absorbed", wait
    if wait.error is not None:
        logger.info(
            "codex.app_server.followup_refused",
            command_uuid=command_uuid,
            reason=wait.error,
        )
        return "refused", wait
    if wait.accepted or wait.turn_id is not None:
        if not wait.accepted:  # its turn started; the answer was lost
            wait.timed_out = True
            _settle_start(state, wait)
        logger.info(
            "codex.app_server.followup_written",
            command_uuid=command_uuid,
            turn_id=wait.turn_id,
        )
        return "started", wait
    wait.timed_out = True
    _settle_start(state, wait)
    logger.warning(
        "codex.app_server.followup_unconfirmed",
        command_uuid=command_uuid,
        sent=wait.sent,
    )
    return "unconfirmed", wait


# --- live sessions (#964-3b; ``live_sessions._CodexLive``) --------------------
#
# The registry entry is the run's own ``AppServerRunState`` in
# ``_RUNS_BY_THREAD`` (kept until its process has exited). Only a run with
# ``live_mode`` takes follow-ups; a per-run one is visible only to steer.

# A follow-up whose turn never starts (its answer lost, or accepted and no
# turn/started) stops counting as pending after this, so the session can't
# look busy forever (Claude's ``_INJECTED_TURN_TIMEOUT_S``).
FOLLOWUP_TURN_TIMEOUT_S = 120.0
HANDOFF_POLL_S = 0.25
_INJECT_OK = frozenset({"started", "absorbed", "unconfirmed"})
_UNSET: Any = object()


def _live_settings() -> tuple[bool, float, float]:
    """``[watchdog] live_sessions``, ``post_result_limbo_grace`` and
    ``live_session_max_s``, read per spawn like Claude's (D1, D11)."""
    enabled, grace, cap = True, 60.0, 14400.0
    try:
        from ..settings import load_settings_if_exists

        loaded = load_settings_if_exists()
        if loaded is not None:
            watchdog = loaded[0].watchdog
            enabled = bool(watchdog.live_sessions)
            grace = float(watchdog.post_result_limbo_grace)
            cap = float(watchdog.live_session_max_s)
    except Exception:  # noqa: BLE001 — settings errors must not block a run
        logger.debug("codex.live_session.settings_load_failed", exc_info=True)
    return enabled, grace, cap


def _expire_stale_start(state: AppServerRunState, now: float | None = None) -> bool:
    """Whether a follow-up is still pending; one whose turn hasn't started
    ``FOLLOWUP_TURN_TIMEOUT_S`` after it was registered is dropped (logged).
    A turn that starts later anyway is Codex's own (``unknown``)."""
    wait = state.pending_start
    if wait is None:
        return False
    waited = (time.monotonic() if now is None else now) - wait.at
    if wait.started or waited < FOLLOWUP_TURN_TIMEOUT_S:
        return True
    state.pending_start = None
    # Its rid stays in ``followup_rids`` (the tombstone): a late answer is
    # then ignored, never read as the first turn's (review of 3b, item 3).
    wait.timed_out = True
    wait.done.set()
    logger.warning(
        "codex.live_session.followup_turn_timeout",
        session_id=state.thread_id,
        command_uuid=wait.command_uuid,
        accepted=wait.accepted,
        waited_s=round(waited, 1),
    )
    return False


def _is_idle(state: AppServerRunState) -> bool:
    """Between turns: the first turn done, none open, no follow-up pending."""
    return (
        state.completed_turns > 0
        and not state.turn_open
        and state.pending_start is None
    )


def _live(session_id: str) -> AppServerRunState | None:
    state = _RUNS_BY_THREAD.get(session_id)
    return state if state is not None and state.live_mode else None


def _accepting(state: AppServerRunState | None) -> bool:
    return (
        state is not None
        and state.live_mode
        and not state.closing
        and state.stopped is None
        and state.peer is not None
        and state.peer.closed_reason is None
    )


async def _notify(state: AppServerRunState, kind: str, payload: dict[str, Any]) -> None:
    for callback in list(state.listeners):
        try:
            result = callback(kind, payload)
            if hasattr(result, "__await__"):
                await result
        except Exception:  # noqa: BLE001 — a listener must never break teardown
            logger.warning(
                "codex.live_session.listener_failed",
                session_id=state.thread_id,
                kind=kind,
                exc_info=True,
            )


async def close_live_session(
    session_id: str,
    reason: str,
    *,
    notice: bool = False,
    only_if_idle: bool = False,
) -> bool:
    """Close a live session's stdin; Codex exits in ~0.1 s and the run ends
    (teardown escalates if it doesn't). Idempotent; False when there is
    nothing (left) to close, or ``only_if_idle`` and a turn or follow-up is
    in flight (re-checked under the lock a follow-up is written under).
    Never quarantined: Codex rollouts are durable, interrupted turns too."""
    state = _live(session_id)
    if state is None:
        return False
    async with state.lock:
        if state.closing:
            return False
        if only_if_idle and not _is_idle(state):
            return False
        mid_turn = not _is_idle(state)
        state.closing = True
        state.closed_at = time.monotonic()
        state.live_close_reason = reason
    logger.info(
        "codex.live_session.stdin_closed",
        session_id=session_id,
        reason=reason,
        turn=state.completed_turns,
        turn_idle=not mid_turn,
        age_s=round(time.monotonic() - state.spawned_at, 1),
    )
    if notice:
        payload: dict[str, Any] = {"reason": reason, "tasks": []}
        if reason == "abs_cap":
            payload["mid_turn"] = mid_turn
            payload["max_s"] = state.live_max_s
        await _notify(state, "closing", payload)
    with contextlib.suppress(Exception):
        await state.proc.stdin.aclose()
    return True


async def _live_ended(state: AppServerRunState, *, died: bool) -> None:
    """After a live run's process is gone: one ``closed`` notice for an
    Untether close, or the #1001 ``died`` notice for an exit nobody asked
    for while idle (a crash, ``kill``; Codex never exits on its own while
    its stdin is open, so rc 0 counts too)."""
    reason = state.live_close_reason
    if reason is not None:
        logger.info(
            "codex.live_session.closed",
            session_id=state.thread_id,
            close_reason=reason,
            quarantined=False,
        )
        await _notify(
            state, "closed", {"reason": reason, "quarantined": False, "tasks": []}
        )
        return
    from ..shutdown import is_shutting_down

    if not died or is_shutting_down():
        return
    from .claude import _exit_cause, _exit_signal, _signal_name

    rc = getattr(state.proc, "returncode", None)
    sig = _exit_signal(rc)
    state.live_exit_cause = _exit_cause(rc)
    logger.warning(
        "codex.live_session.died_unexpectedly",
        session_id=state.thread_id,
        pid=getattr(state.proc, "pid", None),
        rc=rc,
        signal_name=_signal_name(sig),
        exit_cause=state.live_exit_cause,
        age_s=round(time.monotonic() - state.spawned_at, 1),
    )
    await _notify(
        state,
        "died",
        {
            "rc": rc,
            "signal": sig,
            "signal_name": _signal_name(sig),
            "exit_cause": state.live_exit_cause,
            "tasks": [],
            "task_ids": [],
            "quarantined": False,
        },
    )


async def _trust_drift(state: AppServerRunState) -> str | None:
    """§16 item 6: before a follow-up, re-read Codex's config for the
    session's cwd and compare what the spawn's sandbox decision rested on.
    None: unchanged (or a tier that never decided: read-only). ``drift`` or
    ``unverifiable`` (no answer, an error): the caller stops accepting, so
    the message resumes through a fresh, validated spawn (fail closed)."""
    if not state.check_trust:
        return None
    reason: str | None = "unverifiable"
    wait = _ReadWait()

    def register(rid: int) -> None:
        state.read_waits[rid] = wait

    try:
        await state.peer.submit(  # type: ignore[union-attr]
            "config/read", {"cwd": state.cwd}, before_send=register
        )
    except (CodexRpcClosed, CodexRpcWriteTimeout):
        wait.done.set()
    with anyio.move_on_after(FOLLOWUP_RESPONSE_S):
        await wait.done.wait()
    if wait.done.is_set() and wait.error is None and state.spawn_trust is not None:
        changed = _trust_view(state.cwd, wait.result) != state.spawn_trust
        reason = "drift" if changed else None
    if reason is not None:
        logger.warning(
            "codex.live_session.trust_changed",
            session_id=state.thread_id,
            reason=reason,
            error=wait.error,
        )
    return reason


async def inject_when_idle(
    session_id: str,
    text: str,
    *,
    command_uuid: str,
    poll_s: float = 0.2,
    cancel: Any = None,
    recheck: Callable[[], Awaitable[bool]] | None = None,
) -> bool:
    """Queue semantics (D7): wait until the live session is idle, then write
    ``text`` as a follow-up ``turn/start``, or Codex's own
    ``thread/compact/start`` for a bare ``/compact``, under the session
    lock. False: the caller keeps the message for the resume path. A
    refusal closes the idle session first, so that resume isn't left behind
    the idle grace (and nothing is retried into it). ``recheck`` (the
    caller's options/cwd/daily-gate checks) and the transport run again under
    the lock, just before the write: the wait can span a whole turn (#1433,
    #1431)."""
    close_reason = "error"
    while True:
        if cancel is not None and cancel.cancelled:
            return False
        state = _live(session_id)
        if state is None or not _accepting(state) or state.steer_closed:
            return False  # #1765: also once a /cancel is stopping the run
        if (
            not _expire_stale_start(state)
            and _is_idle(state)
            and not _reader_held(state)
        ):
            async with state.lock:
                if not _accepting(state) or state.steer_closed:
                    return False
                if _is_idle(state) and not _reader_held(state):
                    if await _trust_drift(state) is not None:
                        close_reason = "trust_changed"
                        break
                    if (
                        not APP_SERVER_ACTIVE
                        or _respawn_needed(state)
                        or (recheck is not None and not await recheck())
                    ):
                        close_reason = "options_changed"
                        break
                    if cancel is not None and not cancel.claim():
                        return False  # #935: cancelled from its queued card
                    outcome = await start_followup(
                        state,
                        text,
                        command_uuid=command_uuid,
                        compact=_is_compact(text),
                    )
                    if outcome in _INJECT_OK:
                        state.idle_since = None
                        return True
                    if outcome != "busy":
                        break
                    if cancel is not None:
                        # #1867: nothing was written, so its card can drop it.
                        cancel.claimed = False
        await anyio.sleep(poll_s)
    await close_live_session(
        session_id,
        close_reason,
        notice=close_reason == "options_changed",
        only_if_idle=True,
    )
    return False


async def steer_into_session(
    session_id: str,
    text: str,
    *,
    command_uuid: str = "",
    run_options: Any = _UNSET,
    cwd: Any = _UNSET,
    known_questions: Any = None,
    guard: Callable[[], bool] | None = None,
    **_: Any,
) -> str:
    """Steer mode into a live session: mid-turn → ``turn/steer`` (964-2's
    target, ``steered`` / ``window_closed``); idle → the same follow-up
    write as the queue (``written_idle``). Neither when the chat's options
    or directory changed since spawn (``options_changed``: the queue path
    closes and resumes, D8, #1824). A per-run (not live) run is steer-only."""
    state = _RUNS_BY_THREAD.get(session_id)
    live = state is not None and state.live_mode
    trust_changed = False
    if state is not None:
        async with state.lock:
            if state.closing or state.steer_closed:
                return "window_closed"
            idle = live and _is_idle(state)
            if (
                run_options is not _UNSET
                and run_options != state.spawn_options
                and (idle or not steer_options_match(state.spawn_options, run_options))
            ) or _respawn_needed(state):  # #965 D1, #1450
                return "options_changed"
            if cwd is not _UNSET and cwd != state.spawn_cwd:
                logger.info(
                    "codex.live_session.context_changed",
                    session_id=session_id,
                    source="steer",
                    spawn_cwd=None if state.spawn_cwd is None else str(state.spawn_cwd),
                    cwd=None if cwd is None else str(cwd),
                )
                return "options_changed"
            if idle:
                if _reader_held(state):
                    # #1447: its answers would go unread; the queue path
                    # waits for the reader, then writes it.
                    return "result_pending"
                trust_changed = await _trust_drift(state) is not None
                if not trust_changed:
                    outcome = await start_followup(
                        state, text, command_uuid=command_uuid
                    )
                    if outcome not in _INJECT_OK:
                        return "window_closed"
                    state.idle_since = None
                    logger.info(
                        "codex.live_session.steered",
                        session_id=session_id,
                        command_uuid=command_uuid,
                        mid_turn=False,
                    )
                    return "written_idle"
        if trust_changed:
            # Closed outside the lock it takes; the queue path resumes.
            await close_live_session(session_id, "trust_changed", only_if_idle=True)
            return "options_changed"
    outcome = await STEER_BACKEND.steer(
        session_id,
        text,
        command_uuid=command_uuid,
        known_questions=known_questions,
        guard=guard,
    )
    if outcome == "steered" and live:
        logger.info(
            "codex.live_session.steered",
            session_id=session_id,
            command_uuid=command_uuid,
            mid_turn=True,
        )
    return outcome


async def close_steer_window(session_id: str, reason: str) -> bool:
    """No steer lands in a run being cancelled (#775): set under the lock
    a live steer checks; the steer target's ``get`` refuses it too."""
    state = _RUNS_BY_THREAD.get(session_id)
    if state is None:
        return False
    async with state.lock:
        state.steer_closed = True
    if state.peer is not None:
        # A steer already queued behind the writer sees the flag (its
        # guard) or has been written before this returns.
        await state.peer.write_barrier()
    logger.info(
        "codex.live_session.steer_window_closed", session_id=session_id, reason=reason
    )
    return True


async def pause_goal(session_id: str, *, bound_s: float = 1.0) -> bool | None:
    """#1980: pause the goal through the run's own process (~30 ms on 0.180.0),
    before its turn is interrupted: an interrupt leaves it active, and Codex goes
    on with it at the next resume. None: no active goal. False: not confirmed."""
    state = _RUNS_BY_THREAD.get(session_id)
    if state is None:
        return False  # no thread yet, or not any more
    if state.goal_status != "active":
        return None
    state.goal_refused = False
    state.goal_asked = False  # the stop says it
    try:
        await state.peer.submit(*codex_reads.goal_pause(session_id))  # type: ignore[union-attr]
    except (CodexRpcClosed, CodexRpcWriteTimeout):
        return False
    # Polled: the reader (another task) takes the answer.
    with anyio.move_on_after(bound_s):
        while True:
            if state.goal_status != "active" or state.goal_refused:
                break
            await anyio.sleep(0.02)
    logger.info("codex.goal.stopped", session_id=session_id, paused=state.goal_status)
    if state.goal_status == "active":
        return False
    return True if state.goal_status == "paused" else None


async def interrupt_pending_turn(
    session_id: str, *, any_turn: bool = False, bound_s: float = _INTERRUPT_BOUND_S
) -> bool:
    """#845 for Codex: end a live session's open turn that is waiting on the
    user (``waiting`` flags), or any open turn with ``any_turn`` (#1125),
    with ``turn/interrupt``; True once its turn/completed arrived (the
    reader routes both). A per-run run keeps 962-4's path: the cancelled
    reader interrupts."""
    state = _live(session_id)
    if (
        state is None
        or not _accepting(state)
        or not state.turn_open
        or state.turn_id is None
        or not (any_turn or state.waiting)
    ):
        return False
    target = state.turn_id
    state.interrupted_turn = target
    try:
        await state.peer.submit(  # type: ignore[union-attr]
            "turn/interrupt", {"threadId": session_id, "turnId": target}
        )
    except (CodexRpcClosed, CodexRpcWriteTimeout):
        return False
    # Polled: the reader (another task) closes the turn on its turn/completed.
    with anyio.move_on_after(bound_s):
        while True:
            if not (state.turn_open and state.turn_id == target):
                logger.info("codex.live_session.interrupted", session_id=session_id)
                return True
            await anyio.sleep(0.02)
    logger.warning("codex.live_session.interrupt_no_result", session_id=session_id)
    return False


async def close_idle_for_continue(cwd: Path | None) -> int:
    """#1275: close the idle live sessions spawned in ``cwd``."""
    closed = 0
    for sid, state in list(_RUNS_BY_THREAD.items()):
        if state.live_mode and state.spawn_cwd == cwd and not state.waiting:
            closed += await close_live_session(sid, "continue", only_if_idle=True)
    return closed


async def wait_for_handoff(
    session_id: str, timeout_s: float, *, poll_s: float = HANDOFF_POLL_S
) -> str:
    """#633 for Codex: ``free`` (no process owns the thread), ``exited``
    (one did and is gone) or ``timed_out``. Ownership ends only once the
    process has exited (§16 item 4)."""
    if session_id not in _RUNS_BY_THREAD:
        return "free"
    started = time.monotonic()
    with anyio.move_on_after(max(0.0, timeout_s)):
        while True:
            if session_id not in _RUNS_BY_THREAD:
                break
            await anyio.sleep(poll_s)
    outcome = "timed_out" if session_id in _RUNS_BY_THREAD else "exited"
    logger.info(
        "session.handoff_wait_done",
        session_id=session_id,
        outcome=outcome,
        elapsed_s=round(time.monotonic() - started, 1),
    )
    return outcome
