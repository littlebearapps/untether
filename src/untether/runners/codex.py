from __future__ import annotations

import contextlib
import math
import os
import re
import signal
import time
import tomllib
from collections.abc import AsyncIterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import msgspec

from .. import arrival_mode
from ..backends import EngineBackend, EngineConfig
from ..config import ConfigError
from ..context import WEBHOOK_TRIGGER_PREFIX
from ..events import EventFactory
from ..logging import get_logger
from ..model import ActionPhase, EngineId, ResumeToken, UntetherEvent
from ..runner import (
    _URL_RE,
    PRESPAWN_BLOCKED_KEY,
    JsonlStreamState,
    JsonlSubprocessRunner,
    ResumeTokenMixin,
    Runner,
    _rc_label,
    _session_label,
    _stderr_excerpt,
)
from ..schemas import codex as codex_schema
from ..utils import engine_argv
from ..utils.env_policy import (
    NETWORK_ENV_NAMES,
    filtered_env,
    load_env_extras,
    log_dropped_once,
    log_user_extensions_once,
)
from ..utils.error_display import redact_error_secrets
from ..utils.paths import (
    get_run_base_dir,
    get_run_channel_id,
    get_run_thread_id,
    relativize_command,
    relativize_path,
)
from ..utils.subprocess import _pid_alive, signal_pid_group
from .extra_args_guard import (
    SECURITY_DOC_REF,
    BlockedArg,
    BlockedCategory,
    BlockedExtraArgsError,
    dedupe_hits,
    format_blocked,
    iter_option_tokens,
    normalise_value,
    option_value,
)
from .run_options import (
    CODEX_APP_SERVER_ONLY_MODES,
    CODEX_PERMISSION_MODES_APP_SERVER,
    EngineRunOptions,
    get_run_options,
    permission_mode_source,
)

logger = get_logger(__name__)

ENGINE: EngineId = "codex"

# #1241: Codex-only env names on top of the global allowlist (codex-cli
# 0.170.0). ``CODEX_*`` covers CODEX_HOME, CODEX_SQLITE_HOME, CODEX_API_KEY,
# CODEX_ACCESS_TOKEN and CODEX_CA_CERTIFICATE; the ChatGPT login is found via
# HOME (~/.codex), and the keyring credential store needs D-Bus. The #962
# app-server child reuses these two tuples.
_CODEX_ENV_EXTRAS: tuple[str, ...] = (
    "RUST_LOG",
    "DBUS_SESSION_BUS_ADDRESS",
    "OPENAI_FEDERATION_RULE_ID",
    "OPENAI_IDENTITY_TOKEN_FILE",
    "OPENAI_WORKLOAD_IDENTITY_CONTEXT",
    *NETWORK_ENV_NAMES,
)
_CODEX_ENV_PREFIXES: tuple[str, ...] = ("CODEX_",)


def codex_child_env() -> dict[str, str]:
    """The env every ``codex`` child gets (#1241): runs, and ``/auth codex``'s
    login (#1582)."""
    user_exact, user_prefix = load_env_extras()
    log_user_extensions_once(user_exact, user_prefix)
    env = filtered_env(
        extra_allow=(*user_exact, *_CODEX_ENV_EXTRAS),
        extra_prefix=(*user_prefix, *_CODEX_ENV_PREFIXES),
    )
    log_dropped_once(ENGINE, os.environ, env)
    return env


__all__ = [
    "CODEX_SAFE_PERMISSION_MODE",
    "ENGINE",
    "CodexRunner",
    "find_blocked_codex_args",
    "find_exec_only_flag",
    "translate_codex_event",
]

_RESUME_RE = re.compile(r"(?im)^\s*`?codex\s+resume\s+(?P<token>[^`\s]+)`?\s*$")
# #1065: a Codex thread id (``thread.started.thread_id``, a UUID). `codex exec
# resume` (0.162.1) also takes a thread *name*, but an unknown name silently
# starts a new thread instead of failing, and Untether's session tracking
# keys on the UUID the run reports — so a name never resumed under Untether
# (it failed the "emitted session id … but expected …" check) and is refused
# before spawning instead. Recorded in docs/reference/runners/codex/.
_CODEX_THREAD_ID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
# #1066: an absolute path inside a Codex warning's text (``user
# (/home/<user>/.codex/config.toml): `project` is ignored.``). Not preceded
# by a word character, ``~`` or ``.`` (so ``~/x``, ``a/b`` and ``./x`` are
# left alone); stops at the punctuation that wraps a path in prose.
_WARNING_PATH_RE = re.compile(r"(?<![\w~.])/[^\s'\"`<>()\[\]{},;:]+")
_RECONNECTING_RE = re.compile(
    r"^Reconnecting\.{3}\s*(?P<attempt>\d+)/(?P<max>\d+)\s*$",
    re.IGNORECASE,
)
# Flags Untether manages, rejected in ``extra_args`` (#407). NB the name is
# historical: ``--ask-for-approval`` is top-level only and ``codex exec`` never
# reads it (#830), so Untether no longer passes it at all. #209's `find_blocked_codex_args` rejects every spelling
# (`-a`, `-aVALUE`, `--ask-for-approval=…`).
_EXEC_ONLY_FLAGS = {
    "--ask-for-approval",
    "--skip-git-repo-check",
    "--json",
    "--output-schema",
    "--output-last-message",
    "--color",
    "-o",
}
_EXEC_ONLY_PREFIXES = (
    "--output-schema=",
    "--output-last-message=",
    "--color=",
)


# #830: Codex ``safe`` approval policy. `codex exec` ignores the root ``-a``
# (and codex-cli 0.149.0 removed ``untrusted`` outright).
CODEX_SAFE_PERMISSION_MODE = "safe"
# Exec-level (after ``exec``, before ``resume``) so it outranks any root-level
# --sandbox / --yolo / --approve-for-me in extra_args (upstream
# shared_options.rs inherit_exec_root_options) and config.toml sandbox_mode.
# The policy goes with it: exec stopped forcing ``never`` in 0.174.0, and a
# session keeps the approval policy and reviewer it was started with (since
# 0.180.0 Codex's own reviewer in a writable one), which may grant a command
# that asks to leave the sandbox. ``-c`` here outranks extra_args and profiles.
_CODEX_READ_ONLY_ARGS = ("--sandbox", "read-only", "-c", 'approval_policy="never"')
# Values that mean "full auto" (no sandbox flag). `/config` maps its Full auto
# button to "auto" (stored as None); engine_overrides documents it too.
_CODEX_FULL_AUTO_MODES = frozenset({"auto"})
_UNKNOWN_PM_WARNED: set[str] = set()
# #1521: threads last run under Safe. `codex exec resume` restores a thread's
# saved sandbox when no --sandbox is passed (and resume takes none), so Full
# auto on such a thread stays read-only until /new; we say so (Nathan's call:
# a row, not a --sandbox). In memory only: a restart forgets it.
_READ_ONLY_THREADS: set[str] = set()
_READ_ONLY_THREAD_NOTE = (
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} This Codex session last ran"
    " read-only (Safe) and Codex keeps that sandbox on resume: use /new to"
    " leave read-only."
)
# #1866: the same for a session resumed in a folder Codex doesn't trust, which
# gets `--sandbox read-only` (Nathan, 2026-12-27). Thread id -> the folders its
# ⚠️ row was shown in. In memory only as well.
_UNTRUSTED_THREADS: dict[str, set[str]] = {}
# Thread id -> the folder and config files (``_config_stamp``) it was made
# read-only for, and why. The next message there needs no new check; one that may
# write is checked every time, as nothing here sees all that decides it.
_RESTRICTED_THREADS: dict[str, tuple[tuple[Any, ...], str]] = {}
# Rows are cut at 300 characters.
_UNTRUSTED_THREAD_NOTE = (
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} Codex doesn't trust this project,"
    " so this session is read-only now and stays that way in other projects too."
    " Use /new after switching project. To allow writes here, set `trust_level ="
    ' "trusted"` for it in `~/.codex/config.toml`, then /new.'
)
_UNREADABLE_TRUST_NOTE = (
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} The check whether Codex trusts"
    " this project failed ({}), so this session is read-only now and stays that"
    " way. /new resets it: the next one has the project's normal access."
)
_CONFIGURED_READ_ONLY_NOTE = (
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} Your Codex settings make this"
    " project read-only (`sandbox_mode`), so this session is read-only now and"
    " stays that way in other projects too. Use /new after switching project."
)
_STILL_READ_ONLY_NOTE = (
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} This session became read-only in"
    " another project and stays read-only here. /new starts one with this"
    " project's normal access."
)
# #1880: exec can't send a collaboration mode, so a thread Codex saved in plan
# mode goes on planning. shortcut: only threads this process saw planning on
# app-server (``_PLAN_THREADS``); exec's events don't name the mode.
_PLAN_THREAD_NOTE = (
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} This Codex session is still in"
    " Plan mode, so Codex only plans and writes nothing. The exec transport"
    " can't switch it back: use /new."
)
_UNREADABLE_WHY = {
    "timeout": "Codex took too long to answer",
    "unsupported": "this needs codex-cli 0.169.0 or newer",
}
# #1142: (trigger, mode) pairs whose webhook run was moved to ``safe``.
_WEBHOOK_UNKNOWN_PM_WARNED: set[tuple[str, str]] = set()
_WEBHOOK_UNKNOWN_PM_WARNED_MAX = 256


def _is_unknown_permission_mode(mode: str | None) -> bool:
    # The app-server tiers (#421) are known on exec too: refused before
    # spawn there, never run as something else.
    return mode is not None and mode not in CODEX_PERMISSION_MODES_APP_SERVER


CODEX_MODE_NEEDS_APP_SERVER_BLOCK = "codex_mode_needs_app_server"
# #421: tier labels (DEC-5 wording), for the footer and the exec refusal.
CODEX_MODE_LABELS: dict[str, str] = {
    "auto": "Full auto",
    "safe": "Safe",
    "ask": "Ask me",
    "ask-writes": "Ask before writes",
    "review": "Auto-review",
    "plan": "Plan first",  # #965
    "plan-auto": "Plan first (auto)",
}


def codex_mode_needs_app_server_event(
    mode: str | None, resume: ResumeToken | None
) -> UntetherEvent | None:
    """#421: an app-server-only tier on the exec transport is refused before
    spawn, naming the fix; never a silent downgrade. Keeps the session."""
    if mode not in CODEX_APP_SERVER_ONLY_MODES:
        return None
    logger.warning("codex.permission_mode.needs_app_server", mode=mode)
    return EventFactory(ENGINE).completed_error(
        error=(
            f"\N{OCTAGONAL SIGN} Codex's {CODEX_MODE_LABELS[mode]} mode needs the"
            ' app-server transport. Set `transport = "app-server"` under'
            " `[engines.codex]`, or pick Full auto or Safe in /config →"
            " Approval policy."
        ),
        resume=resume,
        usage={PRESPAWN_BLOCKED_KEY: CODEX_MODE_NEEDS_APP_SERVER_BLOCK},
    )


def _webhook_safe_trigger(options: EngineRunOptions | None) -> str | None:
    """#1142: the webhook trigger when an unknown mode must run ``safe``.

    Unknown modes fail open (full auto) for attended runs and crons; a
    webhook's prompt is built from its payload, so it fails closed instead.
    """
    if options is None or not _is_unknown_permission_mode(options.permission_mode):
        return None
    trigger = options.unattended_trigger
    if trigger is None or not trigger.startswith(WEBHOOK_TRIGGER_PREFIX):
        return None
    return trigger


def _warn_webhook_unknown_mode(trigger: str, mode: str) -> None:
    key = (trigger, mode)
    if key in _WEBHOOK_UNKNOWN_PM_WARNED:
        return
    if len(_WEBHOOK_UNKNOWN_PM_WARNED) >= _WEBHOOK_UNKNOWN_PM_WARNED_MAX:
        _WEBHOOK_UNKNOWN_PM_WARNED.clear()
    _WEBHOOK_UNKNOWN_PM_WARNED.add(key)
    logger.warning(
        "codex.webhook_unknown_mode_safe",
        trigger=trigger,
        mode=mode,
        note="unknown Codex permission_mode on a webhook run runs as safe "
        "(--sandbox read-only), not full auto",
    )


def _warn_unknown_permission_mode(mode: str) -> None:
    """Once per distinct value per process: an unknown Codex mode runs full auto."""
    if mode in _UNKNOWN_PM_WARNED:
        return
    _UNKNOWN_PM_WARNED.add(mode)
    logger.warning(
        "codex.permission_mode.unknown",
        mode=mode,
        note="unknown Codex permission_mode runs as full auto; valid: auto, safe",
    )


# clap's argv-rejection lines (#830): a removed/renamed flag or value exits
# rc=2 before any JSONL, so this is the crisp signature for the next drift.
_CLAP_ARGV_ERROR_PREFIXES = (
    "error: invalid value ",
    "error: unexpected argument ",
    "error: a value is required for ",
)


def _clap_argv_error_line(stderr_lines: list[str] | None) -> str | None:
    for line in stderr_lines or ():
        stripped = line.strip()
        if stripped.startswith(_CLAP_ARGV_ERROR_PREFIXES):
            return redact_error_secrets(stripped)[:200]  # #1774
    return None


def find_exec_only_flag(extra_args: list[str]) -> str | None:
    for arg in extra_args:
        if arg in _EXEC_ONLY_FLAGS:
            return arg
        for prefix in _EXEC_ONLY_PREFIXES:
            if arg.startswith(prefix):
                return arg
    return None


# --- #209: `[codex] extra_args` deny-list -----------------------------------
# `find_exec_only_flag` above is kept for back-compat (tests pin its raw-token
# return); `build_runner` uses `find_blocked_codex_args`, a superset.
# extra_args sit at the ROOT (before `exec`), where clap inherits the
# bypass/workspace flags into exec (upstream shared_options.rs
# inherit_exec_root_options). Codex findings Q1; probes in plan 01 §3.3.
_CODEX_MANAGED_HINT = "is managed by Untether and cannot be overridden"
_CODEX_BYPASS_HINT = (
    "bypasses Codex's sandbox, approval or hook-trust checks and is not accepted in"
    f" `extra_args`; see {SECURITY_DOC_REF}"
)
_CODEX_WORKSPACE_HINT = (
    "is managed by Untether: Untether sets the working directory from the"
    " project (`/ctx`, worktrees)"
)
_CODEX_REMOTE_HINT = (
    "runs Codex on another app server; Untether can't apply its permission modes there"
)
_CODEX_CLOUD_HINT = (
    "opens the session on Codex Cloud; Untether can't apply its permission modes there"
)
_CODEX_SUBAGENTS_HINT = (
    "is exec-only and only works on a new prompt, so before `exec` (and on"
    " resume) codex rejects it; set `agents.enabled = false` (or `true`) in"
    " `~/.codex/config.toml` instead"
)
_CODEX_BLOCKED: dict[str, tuple[BlockedCategory, str]] = {
    # managed (existing #407 set, every spelling)
    "--skip-git-repo-check": ("managed", _CODEX_MANAGED_HINT),
    "--json": ("managed", _CODEX_MANAGED_HINT),
    "--output-schema": ("managed", _CODEX_MANAGED_HINT),
    "--output-last-message": ("managed", _CODEX_MANAGED_HINT),
    "--color": ("managed", _CODEX_MANAGED_HINT),
    # managed (new): top-level only and ignored by `codex exec` (#830)
    "--ask-for-approval": (
        "managed",
        "is managed by Untether: `codex exec` ignores it — use /config →"
        " Approval policy",
    ),
    # exec-only: before `exec`, codex rejects them (rc=2 on every run)
    "--ignore-rules": (
        "managed",
        "is managed by Untether: it is exec-only, and before `exec` codex rejects it",
    ),
    "--ignore-user-config": (
        "managed",
        "is managed by Untether: it is exec-only, and before `exec` codex rejects it",
    ),
    # 0.179.0 (#1695): no sandbox/approval effect (children inherit the turn's),
    # but exec-only and fresh-prompt-only, so codex refuses them every run here.
    "--subagents": ("managed", _CODEX_SUBAGENTS_HINT),
    "--no-subagents": ("managed", _CODEX_SUBAGENTS_HINT),
    # bypass
    "--dangerously-bypass-approvals-and-sandbox": ("bypass", _CODEX_BYPASS_HINT),
    "--yolo": ("bypass", _CODEX_BYPASS_HINT),
    "--approve-for-me": ("bypass", _CODEX_BYPASS_HINT),
    "--not-so-yolo": ("bypass", _CODEX_BYPASS_HINT),
    "--dangerously-bypass-hook-trust": ("bypass", _CODEX_BYPASS_HINT),
    # workspace
    "--cd": ("workspace", _CODEX_WORKSPACE_HINT),
    "--worktree": ("workspace", _CODEX_WORKSPACE_HINT),
    # 0.169.0, exec-only: persists project trust for future chats (#1040)
    "--trust": (
        "workspace",
        "saves project trust for this and future Codex chats and is not accepted"
        ' in `extra_args`; set `[projects."<path>"] trust_level` in'
        " `~/.codex/config.toml` yourself",
    ),
    # 0.171.0 (#1394): exec accepts them too; the run would use another app
    # server's config, sandbox, approvals and credentials, outside Untether.
    "--remote": ("workspace", _CODEX_REMOTE_HINT),
    "--remote-auth-token-env": ("workspace", _CODEX_REMOTE_HINT),
    # 0.174.0 (#1514): root-level, and clap accepts them before `exec`; the
    # session would open on Codex Cloud, outside Untether's permission modes.
    "--cloud": ("workspace", _CODEX_CLOUD_HINT),
    "--env": ("workspace", _CODEX_CLOUD_HINT),
    "--": (
        "separator",
        "is not accepted: a bare `--` would turn `exec …` into prompt text",
    ),
}
_CODEX_DANGER_SANDBOX = "danger-full-access"
# D5: case-insensitive substring over the whole `-c key=value` — catches
# sandbox_mode, permission profiles (`:danger-full-access`,
# `:danger-no-sandbox`), inline tables, `bypass_hook_trust` and the
# `dangerously_allow_*` keys without parsing TOML keys.
_CODEX_CONFIG_DANGER_SUBSTRINGS: tuple[str, ...] = (
    "danger-full-access",
    ":danger",
    "bypass",
    "dangerously",
)
# clap short options per `codex --help` / `codex exec --help` (0.157.1).
_CODEX_SHORT_ALIASES: dict[str, str] = {
    "c": "--config",
    "i": "--image",
    "m": "--model",
    "p": "--profile",
    "s": "--sandbox",
    "C": "--cd",
    "a": "--ask-for-approval",
    "o": "--output-last-message",
    "h": "--help",
    "V": "--version",
}
_CODEX_SHORT_VALUE_FLAGS: frozenset[str] = frozenset(
    {"c", "i", "m", "p", "s", "C", "a", "o"}
)


def _config_override_text(override: str) -> str:
    """#1602: the raw ``key=value`` plus its TOML-decoded key and value, so a
    ``\\uXXXX`` escape or a quoted key can't hide a deny-listed word. Codex
    parses the value as TOML and uses the raw string when that fails."""
    key, _, value = override.partition("=")
    decoded = [override]
    for doc in (f"{key} = 0", f"v = {value}"):
        with contextlib.suppress(tomllib.TOMLDecodeError):
            decoded.append(repr(tomllib.loads(doc)))
    return " ".join(decoded)


def find_blocked_codex_args(extra_args: list[str]) -> list[BlockedArg]:
    """Every blocked flag in *extra_args* (#209), deduped, in order.

    Root `-s/--sandbox read-only|workspace-write` stays allowed: it is the
    documented way to pick a full-auto sandbox, and safe mode's exec-level
    `--sandbox read-only` outranks it (#830 R4). Only `danger-full-access`
    is refused (D3).
    """
    hits: list[BlockedArg] = []
    for tok in iter_option_tokens(
        extra_args,
        short_aliases=_CODEX_SHORT_ALIASES,
        short_value_flags=_CODEX_SHORT_VALUE_FLAGS,
    ):
        rule = _CODEX_BLOCKED.get(tok.flag)
        if rule is not None:
            category, hint = rule
            hits.append(BlockedArg(flag=tok.flag, category=category, hint=hint))
            continue
        if tok.flag == "--sandbox":
            value = option_value(extra_args, tok)
            if value is not None and normalise_value(value) == _CODEX_DANGER_SANDBOX:
                hits.append(
                    BlockedArg(
                        flag="--sandbox",
                        category="bypass",
                        hint=f"with `{_CODEX_DANGER_SANDBOX}` {_CODEX_BYPASS_HINT}",
                    )
                )
        elif tok.flag == "--config":
            value = option_value(extra_args, tok)
            lowered = _config_override_text(value).lower() if value else ""
            matched = next(
                (sub for sub in _CODEX_CONFIG_DANGER_SUBSTRINGS if sub in lowered),
                None,
            )
            if matched is not None:
                hits.append(
                    BlockedArg(
                        flag="--config",
                        category="bypass",
                        hint=(
                            f"with a value mentioning `{matched}` {_CODEX_BYPASS_HINT}"
                        ),
                    )
                )
    return dedupe_hits(hits)


# #962: `codex app-server --help` (0.170.0) options a user may set; the rest
# are transport/auth plumbing Untether owns, or exec-only.
_APP_SERVER_ALLOWED_FLAGS = frozenset(
    {"--config", "--enable", "--disable", "--strict-config"}
)


def find_non_app_server_args(extra_args: list[str]) -> list[BlockedArg]:
    """Flags `transport = "app-server"` refuses: everything but the allow-list."""
    return dedupe_hits(
        [
            BlockedArg(
                flag=tok.flag,
                category="managed",
                hint='is not accepted with `transport = "app-server"`; only'
                " `-c`, `--enable`, `--disable` and `--strict-config` are",
            )
            for tok in iter_option_tokens(
                extra_args,
                short_aliases=_CODEX_SHORT_ALIASES,
                short_value_flags=_CODEX_SHORT_VALUE_FLAGS,
            )
            if tok.flag not in _APP_SERVER_ALLOWED_FLAGS
        ]
    )


def _parse_reconnect_message(message: str) -> tuple[int, int] | None:
    match = _RECONNECTING_RE.match(message)
    if not match:
        return None
    try:
        attempt = int(match.group("attempt"))
        max_attempts = int(match.group("max"))
    except (TypeError, ValueError):
        return None
    return (attempt, max_attempts)


def _short_tool_name(server: str | None, tool: str | None) -> str:
    name = ".".join(part for part in (server, tool) if part)
    return name or "tool"


def _summarize_tool_result(result: Any) -> dict[str, Any] | None:
    if isinstance(result, codex_schema.McpToolCallItemResult):
        summary: dict[str, Any] = {}
        content = result.content
        if isinstance(content, list):
            summary["content_blocks"] = len(content)
        elif content is not None:
            summary["content_blocks"] = 1
        summary["has_structured"] = result.structured_content is not None
        return summary or None

    if isinstance(result, dict):
        summary = {}
        content = result.get("content")
        if isinstance(content, list):
            summary["content_blocks"] = len(content)
        elif content is not None:
            summary["content_blocks"] = 1

        structured_key: str | None = None
        if "structured_content" in result:
            structured_key = "structured_content"
        elif "structured" in result:
            structured_key = "structured"

        if structured_key is not None:
            summary["has_structured"] = result.get(structured_key) is not None
        return summary or None

    return None


def _normalize_change_list(changes: list[Any]) -> list[dict[str, str]]:
    normalized: list[dict[str, str]] = []
    for change in changes:
        path: str | None = None
        kind: str | None = None
        if isinstance(change, codex_schema.FileUpdateChange):
            path = change.path
            kind = change.kind
        elif isinstance(change, dict):
            path = change.get("path")
            kind = change.get("kind")
        if not isinstance(path, str) or not path:
            continue
        entry = {"path": path}
        if isinstance(kind, str) and kind:
            entry["kind"] = kind
        normalized.append(entry)
    return normalized


def _format_change_summary(changes: list[Any]) -> str:
    paths: list[str] = []
    for change in changes:
        if isinstance(change, codex_schema.FileUpdateChange):
            if change.path:
                paths.append(change.path)
            continue
        if isinstance(change, dict):
            path = change.get("path")
            if isinstance(path, str) and path:
                paths.append(path)
    if not paths:
        total = len(changes)
        if total <= 0:
            return "files"
        return f"{total} files"
    return ", ".join(str(path) for path in paths)


_WEB_SEARCH_MAX_QUERIES = 3


def _str_field(obj: object, key: str) -> str:
    """``obj[key]`` when ``obj`` is a dict and the value is a non-empty str."""
    if not isinstance(obj, dict):
        return ""
    value = obj.get(key)
    return value if isinstance(value, str) else ""


def _web_search_title(query: str | None, action: object) -> tuple[str, str]:
    """Return ``(title, action_type)`` for a Codex ``web_search`` item (#419).

    Never raises: ``action`` is whatever JSON arrived (the schema leaves it
    untyped). A non-dict action is treated as absent; non-str
    ``type``/``query``/``url``/``pattern`` values are ignored; ``queries``
    contributes only its str elements.
    """
    query = query if isinstance(query, str) else ""
    action_type = _str_field(action, "type")
    if action_type == "search":
        title = _str_field(action, "query") or query
        if not title and isinstance(action, dict):
            raw = action.get("queries")
            queries = (
                [q for q in raw if isinstance(q, str) and q]
                if isinstance(raw, list)
                else []
            )
            if queries:
                title = " · ".join(queries[:_WEB_SEARCH_MAX_QUERIES])
                extra = len(queries) - _WEB_SEARCH_MAX_QUERIES
                if extra > 0:
                    title += f" (+{extra} more)"
        return (title or "web search", "search" if title else "other")
    if action_type == "open_page":
        return (_str_field(action, "url") or query or "page", "open_page")
    if action_type == "find_in_page":
        pattern = _str_field(action, "pattern")
        url = _str_field(action, "url")
        if pattern and url:
            title = f'"{pattern}" in {url}'
        elif pattern:
            title = f'"{pattern}"'
        else:
            title = url or query or "page"
        return (title, "find_in_page")
    # "other", absent or an unknown future type.
    if query:
        return (query, "search")
    return ("web search", "other")


@dataclass(frozen=True, slots=True)
class _TodoSummary:
    done: int
    total: int
    next_text: str | None


def _summarize_todo_list(items: Any) -> _TodoSummary:
    if not isinstance(items, list):
        return _TodoSummary(done=0, total=0, next_text=None)

    done = 0
    total = 0
    next_text: str | None = None

    for raw_item in items:
        if isinstance(raw_item, codex_schema.TodoItem):
            total += 1
            if raw_item.completed:
                done += 1
                continue
            if next_text is None:
                next_text = raw_item.text
            continue
        if not isinstance(raw_item, dict):
            continue
        total += 1
        completed = raw_item.get("completed") is True
        if completed:
            done += 1
            continue
        if next_text is None:
            text = raw_item.get("text")
            next_text = str(text) if text is not None else None

    return _TodoSummary(done=done, total=total, next_text=next_text)


def _todo_title(summary: _TodoSummary) -> str:
    if summary.total <= 0:
        return "todo"
    if summary.next_text:
        return f"todo {summary.done}/{summary.total}: {summary.next_text}"
    return f"todo {summary.done}/{summary.total}: done"


@dataclass(frozen=True, slots=True)
class _AgentMessageSummary:
    text: str
    phase: str | None


def _select_final_answer(agent_messages: list[_AgentMessageSummary]) -> str | None:
    for message in reversed(agent_messages):
        if message.phase == "final_answer":
            return message.text
    for message in reversed(agent_messages):
        if message.phase in {None, ""}:
            return message.text
    return None


def _translate_item_event(
    phase: ActionPhase, item: codex_schema.ThreadItem, *, factory: EventFactory
) -> list[UntetherEvent]:
    match item:
        case codex_schema.AgentMessageItem(
            id=action_id,
            text=text,
            phase="commentary",
        ):
            detail = {"phase": "commentary"}
            if phase in {"started", "updated"}:
                return [
                    factory.action(
                        phase=phase,
                        action_id=action_id,
                        kind="note",
                        title=text,
                        detail=detail,
                    )
                ]
            if phase == "completed":
                return [
                    factory.action_completed(
                        action_id=action_id,
                        kind="note",
                        title=text,
                        detail=detail,
                        ok=True,
                    )
                ]
            return []
        case codex_schema.AgentMessageItem():
            return []
        case codex_schema.ErrorItem(id=action_id, message=message):
            if phase != "completed":
                return []
            message = _warning_display_text(message)
            # #987: a non-fatal warning (e.g. an ignored config key), not a
            # failed step — ok=True with a leading ⚠️ renders the ⚠️ as the
            # row's status instead of ✗ (#868).
            return [
                factory.action_completed(
                    action_id=action_id,
                    kind="warning",
                    title=f"\N{WARNING SIGN}\N{VARIATION SELECTOR-16} {message}",
                    detail={"message": message},
                    ok=True,
                    message=message,
                    level="warning",
                ),
            ]
        case codex_schema.CommandExecutionItem(
            id=action_id,
            command=command,
            exit_code=exit_code,
            status=status,
        ):
            title = relativize_command(command)
            if phase in {"started", "updated"}:
                return [
                    factory.action(
                        phase=phase,
                        action_id=action_id,
                        kind="command",
                        title=title,
                    )
                ]
            if phase == "completed":
                ok = status == "completed"
                if isinstance(exit_code, int):
                    ok = ok and exit_code == 0
                detail = {"exit_code": exit_code, "status": status}
                return [
                    factory.action_completed(
                        action_id=action_id,
                        kind="command",
                        title=title,
                        detail=detail,
                        ok=ok,
                    ),
                ]
        case codex_schema.McpToolCallItem(
            id=action_id,
            server=server,
            tool=tool,
            arguments=arguments,
            status=status,
            result=result,
            error=error,
        ):
            title = _short_tool_name(server, tool)
            detail: dict[str, Any] = {
                "server": server,
                "tool": tool,
                "status": status,
                "arguments": arguments,
            }

            if phase in {"started", "updated"}:
                return [
                    factory.action(
                        phase=phase,
                        action_id=action_id,
                        kind="tool",
                        title=title,
                        detail=detail,
                    )
                ]
            if phase == "completed":
                ok = status == "completed" and error is None
                if error is not None:
                    detail["error_message"] = str(error.message)
                result_summary = _summarize_tool_result(result)
                if result_summary is not None:
                    detail["result_summary"] = result_summary
                return [
                    factory.action_completed(
                        action_id=action_id,
                        kind="tool",
                        title=title,
                        detail=detail,
                        ok=ok,
                    ),
                ]
        case codex_schema.WebSearchItem(
            id=action_id, query=query, action=ws_action, results=results
        ):
            title, action_type = _web_search_title(query, ws_action)
            detail = {"query": query or "", "action_type": action_type}
            url = _str_field(ws_action, "url")
            if url:
                detail["url"] = url
            if isinstance(results, list):
                # Only the count — raw results (page content) are never copied.
                detail["result_count"] = len(results)
            if phase in {"started", "updated"}:
                return [
                    factory.action(
                        phase=phase,
                        action_id=action_id,
                        kind="web_search",
                        title=title,
                        detail=detail,
                    )
                ]
            if phase == "completed":
                return [
                    factory.action_completed(
                        action_id=action_id,
                        kind="web_search",
                        title=title,
                        detail=detail,
                        ok=True,
                    )
                ]
        case codex_schema.FileChangeItem(id=action_id, changes=changes, status=status):
            if phase != "completed":
                return []
            title = _format_change_summary(changes)
            normalized_changes = _normalize_change_list(changes)
            detail = {
                "changes": normalized_changes,
                "status": status,
                "error": None,
            }
            ok = status == "completed"
            return [
                factory.action_completed(
                    action_id=action_id,
                    kind="file_change",
                    title=title,
                    detail=detail,
                    ok=ok,
                )
            ]
        case codex_schema.TodoListItem(id=action_id, items=items):
            summary = _summarize_todo_list(items)
            title = _todo_title(summary)
            detail = {"done": summary.done, "total": summary.total}
            if phase in {"started", "updated"}:
                return [
                    factory.action(
                        phase=phase,
                        action_id=action_id,
                        kind="note",
                        title=title,
                        detail=detail,
                    )
                ]
            if phase == "completed":
                return [
                    factory.action_completed(
                        action_id=action_id,
                        kind="note",
                        title=title,
                        detail=detail,
                        ok=True,
                    )
                ]
        case codex_schema.ReasoningItem(id=action_id, text=text):
            if phase in {"started", "updated"}:
                return [
                    factory.action(
                        phase=phase,
                        action_id=action_id,
                        kind="note",
                        title=text,
                    )
                ]
            if phase == "completed":
                return [
                    factory.action_completed(
                        action_id=action_id,
                        kind="note",
                        title=text,
                        ok=True,
                    )
                ]
    return []


def _warning_display_text(message: str) -> str:
    """#1066: a Codex warning as shown in Telegram — no home or host paths.

    A path inside the run's project becomes relative, one under the home
    directory becomes ``~/…`` (so ``~/.codex/config.toml`` still tells the
    user which file to fix), any other absolute path ``[path]``, and URLs
    ``[url]`` — the same treatment engine stderr gets (``_sanitise_stderr``,
    #208 / #1033), kept readable for a row the user acts on.
    """
    text = _URL_RE.sub("[url]", message)
    home = os.path.expanduser("~")

    def _replace(match: re.Match[str]) -> str:
        path = match.group(0)
        if path.count("/") < 2:
            return path  # ``/help``-style words, not a filesystem path
        relative = relativize_path(path)
        if relative != path:
            return relative
        if home not in ("", "/") and (path == home or path.startswith(f"{home}/")):
            return f"~{path[len(home) :]}"
        return "[path]"

    return _WARNING_PATH_RE.sub(_replace, text)


# #1240: codex-cli >= 0.169.0 prints this on stderr only, before the JSON
# stream, when an untrusted project has a .codex/ folder. Match the stable
# prefix; the rest of the sentence changes between versions.
_UNTRUSTED_PROJECT_PREFIX = "warning: Untrusted project-local configuration is disabled"
_UNTRUSTED_PROJECT_NOTE = (
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} Codex skipped this project's"
    " `.codex/` settings (MCP servers, hooks, rules) because the project isn't"
    " trusted. Untether doesn't trust projects for you: add"
    ' `[projects."<repo root>"] trust_level = "trusted"` to'
    " `~/.codex/config.toml`."
)


def translate_codex_event(
    event: codex_schema.ThreadEvent,
    *,
    title: str,
    factory: EventFactory,
    meta: dict[str, Any] | None = None,
) -> list[UntetherEvent]:
    match event:
        case codex_schema.ThreadStarted(thread_id=thread_id):
            logger.info("codex.session.started", session_id=thread_id)
            token = ResumeToken(engine=ENGINE, value=thread_id)
            return [factory.started(token, title=title, meta=meta)]
        case codex_schema.ItemStarted(item=item):
            return _translate_item_event("started", item, factory=factory)
        case codex_schema.ItemUpdated(item=item):
            return _translate_item_event("updated", item, factory=factory)
        case codex_schema.ItemCompleted(item=item):
            return _translate_item_event("completed", item, factory=factory)
        case _:
            logger.debug(
                "codex.event.unrecognised",
                event_type=type(event).__name__,
            )
            return []


_QUESTION_WAIT_NOTE = (
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} Codex seemed to be only waiting for"
    " an answer, so Untether ended this run. Reply to go on."
)


@dataclass(slots=True)
class _QuestionWait:
    """#1933: is exec's Codex doing nothing but waiting for an answer?

    With its sleep tool off, Codex waits with a timer in its code tool, or for
    agents it doesn't have. Exec names the tool but not what runs in it, so a
    timer is a code cell (``exec``, then ``wait`` while it runs on) in which
    nothing else happens. No time counts while a command, a tool or an agent is
    still at work.

    Silence has the long limit: it can't be told from Codex thinking or writing.
    Exec reports a cell as completed when it only yields, a ``wait`` not until
    it returns, and nothing while Codex writes (seen: 223 s). In a resumed run
    it reports no tools at all (0.180.0). There a final answer that doesn't end
    the turn is the only sign of a question, so it has the long limit too.
    shortcut: a shell ``sleep`` counts as work, until Codex waits that way
    without being told to."""

    asked: bool = False
    shown: bool = False  # the question is on the card
    worked: bool = False  # it may be at work on something since it asked
    waited: float = 0.0  # seconds spent in timers since the last work
    cell_since: float | None = None  # a timer tool is open
    quiet_since: float = 0.0  # the last event
    for_agents: bool = False  # the last timer waits for agents it doesn't have
    open_work: set[str] = field(default_factory=set)
    agents: int = 0

    def turn_edge(self) -> None:
        self.asked = self.shown = self.worked = self.for_agents = False
        self.waited = 0.0
        self.cell_since = None

    def note(self, item: Any, *, started: bool, now: float) -> None:
        since = self.quiet_since if self.cell_since is None else self.cell_since
        self.quiet_since = now
        if isinstance(
            item,
            codex_schema.AgentMessageItem
            | codex_schema.ReasoningItem
            | codex_schema.TodoListItem  # open until the turn ends
            | codex_schema.ErrorItem,
        ):
            # Just after the question it's "I'll wait"; later on Codex went on.
            # ``waited`` stays, or a word after each timer would wait for ever.
            if self.waited or self.cell_since is not None:
                self.worked = True
            if getattr(item, "phase", None) == "final_answer":
                self.shown = False
                if not self.asked:
                    self.turn_edge()
                    self.asked = self.worked = True
            return
        self.open_work.discard(item.id)
        tool = None
        if isinstance(item, codex_schema.UnknownItem):
            if item.item_type == "tool_call":
                tool = item.payload.get("tool")
            elif (
                item.item_type == "sub_agent_activity"
                and not started
                and item.payload.get("kind") in ("completed", "interrupted")
            ):
                self.agents = max(0, self.agents - 1)
        elif isinstance(item, codex_schema.CollabToolCallItem):
            if item.tool == "wait" and not self.agents:
                tool = "wait"
            elif item.tool != "wait" and not started and item.status == "completed":
                self.agents += 1  # spawned, or given more to do
        if tool == "request_user_input_async":
            self.turn_edge()
            self.asked = True
        elif tool in ("exec", "wait", "sleep"):
            self.for_agents = isinstance(item, codex_schema.CollabToolCallItem)
            if started:
                self.cell_since = now
                return
            if tool == "wait" and self.cell_since is None:
                # Codex's code ``wait`` has no started event: Codex may have
                # been thinking, and the cell done long since.
                self.worked = True
            self.waited += now - since
            self.cell_since = None
        else:
            self.worked = True
            self.waited = 0.0
            if self.cell_since is not None:
                self.cell_since = now
            if started:
                self.open_work.add(item.id)

    def left(self, now: float, *, idle_s: float, long_s: float) -> float | None:
        """Seconds until the wait has lasted long enough; None = not waiting."""
        if not self.asked or self.open_work or self.agents:
            return None
        limit = long_s if self.worked and not self.for_agents else idle_s
        left = limit - self.waited
        if self.cell_since is not None:
            return left - (now - self.cell_since)
        return left if left <= 0 else long_s - (now - self.quiet_since)


def _starts_turn(raw_line: bytes) -> bool:
    if b"turn.started" not in raw_line:
        return False
    with contextlib.suppress(msgspec.DecodeError):
        event = msgspec.json.decode(raw_line)
        return isinstance(event, dict) and event.get("type") == "turn.started"
    return False


def stricter_mode_now(options: Any) -> str | None:
    """#1981: the chat's mode, if it is stricter by now than the one a run with
    *options* works in. A cron or webhook run keeps its own."""
    chat_id = get_run_channel_id()
    if chat_id is None or (options is not None and options.unattended_trigger):
        return None
    return arrival_mode.stricter_than_turn(
        chat_id, get_run_thread_id(), ENGINE, options, None
    )


@dataclass(slots=True)
class CodexRunState:
    factory: EventFactory
    note_seq: int = 0
    final_answer: str | None = None
    turn_agent_messages: list[_AgentMessageSummary] = field(default_factory=list)
    # #1882: the questions among them; what Codex says next must not hide one.
    turn_questions: list[str] = field(default_factory=list)
    question_wait: _QuestionWait = field(default_factory=_QuestionWait)  # #1933
    turn_index: int = 0
    # #987: Codex emits each config warning twice (two item ids, one message).
    seen_warnings: set[str] = field(default_factory=set)
    # The argv build_args produced for this run (the prompt goes via stdin),
    # kept for the #830 `codex.argv.rejected` diagnostic.
    argv: list[str] | None = None
    # #1240: Codex said on stderr that it disabled the project's .codex/ layer.
    untrusted_project_config: bool = False
    untrusted_note_sent: bool = False
    # #1360: the started event named a model (else one may follow later).
    model_shown: bool = False
    # #1747: a resumed run, and the model passed for it with no chat override.
    resumed: bool = False
    resume_model: str | None = None
    # #1866: a resumed exec run's folder check: ((folder, config stamp), problem).
    folder_check: tuple[tuple[Any, ...], str | None] | None = None
    # #1981: the chat's stricter mode that its goal is, or was, paused for.
    goal_mode: str | None = None
    # #1551: why this run can't write, for the final (rows aren't kept there).
    session_notes: list[str] = field(default_factory=list)
    # Duck-typed by the bridge's live-session predicates. ``live_mode``: the
    # process works on after the run's first turn, and later turns are
    # TurnEvent segments. ``turn_open`` spans a turn; ``completed_turns``
    # counts the finished ones.
    live_mode: bool = False
    turn_open: bool = False
    completed_turns: int = 0
    # #1746: exec's usage summed over this process's turns.
    usage_total: dict[str, int] = field(default_factory=dict)


def extra_arg_values(extra_args: list[str], flag: str) -> list[str]:
    """The values given for *flag* (long name) in ``extra_args``."""
    return [
        value
        for tok in iter_option_tokens(
            extra_args,
            short_aliases=_CODEX_SHORT_ALIASES,
            short_value_flags=_CODEX_SHORT_VALUE_FLAGS,
        )
        if tok.flag == flag and (value := option_value(extra_args, tok)) is not None
    ]


def _run_folder() -> str:
    """The run's folder with links resolved, as Codex sees its own cwd."""
    return str((get_run_base_dir() or Path.cwd()).resolve())


# #1882: this run's Codex CLI has a sleep tool to turn off.
_NO_SLEEP: ContextVar[bool] = ContextVar("codex_no_sleep", default=False)
# #1866: this run's folder check, from ``run_impl`` to ``new_state``.
_FOLDER_CHECK: ContextVar[tuple[tuple[Any, ...], str | None] | None] = ContextVar(
    "untether_codex_folder_check", default=None
)


class CodexRunner(ResumeTokenMixin, JsonlSubprocessRunner):
    engine: EngineId = ENGINE
    resume_re = _RESUME_RE
    model: str | None = None
    logger = logger
    # How failures name the process ("codex app-server" on #962's transport).
    process_label = "codex exec"
    # #421: which tiers /config offers and whether diff preview applies.
    transport = "exec"

    def __init__(
        self,
        *,
        codex_cmd: str,
        extra_args: list[str],
        title: str = "Codex",
    ) -> None:
        self.codex_cmd = codex_cmd
        self.extra_args = extra_args
        self.session_title = title

    def command(self) -> str:
        return self.codex_cmd

    async def run_impl(
        self, prompt: str, resume: ResumeToken | None
    ) -> AsyncIterator[UntetherEvent]:
        # #421: exec can't ask, so the prompting tiers are refused here.
        refusal = codex_mode_needs_app_server_event(self._permission_mode(), resume)
        if refusal is not None:
            yield refusal
            return
        run_options = get_run_options()
        from . import codex_app_server

        _NO_SLEEP.set(
            await anyio.to_thread.run_sync(
                codex_app_server.knows_feature, self.codex_cmd, "sleep_tool"
            )
        )
        _FOLDER_CHECK.set(None)
        if resume is not None:
            blocked = None
            checked: list[tuple[tuple[Any, ...], str | None]] = []
            async with anyio.create_task_group() as tg:  # two reads at once
                if self._permission_mode() != CODEX_SAFE_PERMISSION_MODE:
                    tg.start_soon(self._check_folder, resume, checked)
                if (
                    not (run_options and run_options.model)
                    and not self.model_in_extra_args()
                ):
                    from . import codex_reads

                    blocked = await codex_reads.ensure_effective_model(
                        self, str(get_run_base_dir() or Path.cwd()), resume
                    )
            if blocked is not None:
                yield blocked
                return
            _FOLDER_CHECK.set(checked[0] if checked else None)
        async with contextlib.aclosing(
            JsonlSubprocessRunner.run_impl(self, prompt, resume)
        ) as events:
            async for evt in events:
                yield evt

    async def _check_folder(
        self,
        resume: ResumeToken,
        out: list[tuple[tuple[Any, ...], str | None]],
    ) -> None:
        """#1866: may this session write in the run's folder?"""
        from . import codex_reads

        cwd = _run_folder()
        key = (cwd, codex_reads._config_stamp(cwd))
        last = None if resume.is_continue else _RESTRICTED_THREADS.get(resume.value)
        if last is not None and last[0] == key:
            out.append(last)
        else:
            out.append((key, await codex_reads.folder_problem(self, cwd)))

    def check_resume_value(self, value: Any) -> str:
        """#1065: only a thread UUID — anything else would start an orphan
        thread (see ``_CODEX_THREAD_ID_RE``)."""
        engine_argv.check_resume(value)
        if _CODEX_THREAD_ID_RE.fullmatch(value) is None:
            raise engine_argv.EngineArgvError("resume", "not_a_session")
        return value

    def build_args(
        self,
        prompt: str,
        resume: ResumeToken | None,
        *,
        state: Any,
    ) -> list[str]:
        run_options = get_run_options()
        # #1882: nobody can answer an exec run, but Codex can ask and then sleep
        # for 12 hours. First, so the user's own ``-c`` wins.
        no_sleep = ["-c", "features.sleep_tool=false"] if _NO_SLEEP.get() else []
        args = [*no_sleep, *self.extra_args]
        if resume is not None and not (run_options and run_options.model):
            # #1747: a resumed thread otherwise keeps its saved model (and
            # reasoning level), such as one cleared with `/model clear`.
            # ``run_impl`` had it read; if that failed or took too long, the
            # saved model stays and the footer names none.
            model = self._codex_config_model()
            if model and engine_argv.model_problem(model) is None:
                args.append(engine_argv.joined("--model", model))
                if isinstance(state, CodexRunState):
                    state.resume_model = model
        if run_options is not None:
            if run_options.model:
                # #1034: validated + joined, never a separate value token.
                args.append(
                    engine_argv.joined(
                        "--model", engine_argv.check_model(str(run_options.model))
                    )
                )
            if run_options.reasoning:
                args.extend(
                    [
                        "-c",
                        f"model_reasoning_effort={run_options.reasoning}",
                    ]
                )
        # #423: after extra_args (a later -c wins), before `exec`.
        web_search = run_options.web_search if run_options is not None else None
        if web_search is not None:
            args.extend(["-c", f'web_search="{"live" if web_search else "disabled"}"'])
        # No --ask-for-approval: `codex exec` never reads the root -a, and
        # `untrusted` is rejected from 0.149.0 (#830).
        args.extend(
            [
                "exec",
                "--json",
                "--skip-git-repo-check",
                "--color=never",
            ]
        )
        raw_mode = run_options.permission_mode if run_options is not None else None
        webhook = _webhook_safe_trigger(run_options)
        if webhook is not None and raw_mode is not None:
            _warn_webhook_unknown_mode(webhook, raw_mode)
        mode = self._permission_mode()
        check = state.folder_check if isinstance(state, CodexRunState) else None
        if mode == CODEX_SAFE_PERMISSION_MODE or (check and check[1]):
            # Must sit before `resume`: `codex exec resume` has no --sandbox.
            # #1866: also for a session moved to a folder Codex doesn't trust.
            args.extend(_CODEX_READ_ONLY_ARGS)
        if mode is not None and _is_unknown_permission_mode(mode):
            _warn_unknown_permission_mode(mode)
        if resume:
            # #1866: a resumed thread otherwise works in the folder it was saved
            # with. The very folder that was checked; before `resume`, which has
            # no --cd.
            args.append(
                engine_argv.joined("--cd", check[0][0] if check else _run_folder())
            )
            if resume.is_continue:
                args.extend(["resume", "--last", "-"])
            else:
                # #1034: the session id is positional, so there is no joined
                # form — clap (0.160.1) reads a dash-leading one as an option
                # of `exec resume`. Validation is the whole defence here.
                args.extend(["resume", self.check_resume_value(resume.value), "-"])
        else:
            args.append("-")
        if isinstance(state, CodexRunState):
            state.argv = list(args)
        return args

    def _permission_mode(self) -> str | None:
        """The run's Codex mode: the per-chat (or cron) value, except that a
        webhook with an unknown mode runs ``safe`` (#1142)."""
        run_options = get_run_options()
        if _webhook_safe_trigger(run_options) is not None:
            return CODEX_SAFE_PERMISSION_MODE
        return run_options.permission_mode if run_options is not None else None

    def permission_mode_label(self) -> str | None:
        """#1529: the footer's mode label before ``thread.started`` (bridge
        seed); exec labels only Safe."""
        if self._permission_mode() == CODEX_SAFE_PERMISSION_MODE:
            return CODEX_SAFE_PERMISSION_MODE
        return None

    def new_state(self, prompt: str, resume: ResumeToken | None) -> CodexRunState:
        return CodexRunState(
            factory=EventFactory(ENGINE),
            resumed=resume is not None,
            folder_check=_FOLDER_CHECK.get() if resume is not None else None,
        )

    def _late_model_meta(
        self, state: CodexRunState, found_session: ResumeToken | None
    ) -> list[UntetherEvent]:
        """#1360: the first run's warm-up read usually lands after
        ``thread.started``; a supplementary started event carries the model
        once it is known (3-event contract allows meta-only repeats)."""
        # #1747: the config's model may not be the one a resumed thread kept.
        if state.model_shown or state.resumed or found_session is None:
            return []
        model = self._codex_config_model()
        if not model:
            return []
        state.model_shown = True
        return [
            state.factory.started(
                found_session, title=self.session_title, meta={"model": model}
            )
        ]

    def model_in_extra_args(self) -> bool:
        """shortcut: a config read can't apply these (a profile can name its
        own model, DEC-19); show no model rather than a wrong one."""
        return any(
            tok.flag in {"--model", "--profile"}
            for tok in iter_option_tokens(
                self.extra_args,
                short_aliases=_CODEX_SHORT_ALIASES,
                short_value_flags=_CODEX_SHORT_VALUE_FLAGS,
            )
        )

    def _codex_config_model(self) -> str | None:
        """#1360: the model Codex runs with no chat override, from the cached
        config/read + model/list for this run's cwd. Peek only."""
        if self.model_in_extra_args():
            return None
        from . import codex_reads

        return codex_reads.peek_effective_model(
            self.codex_cmd, str(get_run_base_dir() or Path.cwd())
        )

    def on_spawned(self, *, state: Any, pid: int) -> None:
        # DEC-27 (#966/#846): fill the quota and catalogue caches in the
        # background once the run's own process exists; never awaited.
        from . import codex_reads

        codex_reads.maybe_warm_up(self, str(get_run_base_dir() or Path.cwd()))

    def on_stderr_line(self, line: str, *, state: Any, proc: Any) -> None:
        # #1240: Untether never grants trust (no `--trust`); it only reports it.
        if state.untrusted_project_config or not line.startswith(
            _UNTRUSTED_PROJECT_PREFIX
        ):
            return
        state.untrusted_project_config = True
        logger.info("codex.project_config_untrusted", cwd=str(get_run_base_dir()))

    def _untrusted_note(self, state: CodexRunState) -> list[UntetherEvent]:
        """The #1240 ⚠️ row, at most once per run."""
        if not state.untrusted_project_config or state.untrusted_note_sent:
            return []
        state.untrusted_note_sent = True
        return [
            state.factory.action_completed(
                action_id="codex.untrusted_project",
                kind="warning",
                title=_UNTRUSTED_PROJECT_NOTE,
                ok=True,
                level="warning",
            )
        ]

    @staticmethod
    def _cannot_write_note(
        state: CodexRunState, action_id: str, title: str
    ) -> list[UntetherEvent]:
        """A ⚠️ row saying why the session can't write; the final repeats it."""
        state.session_notes.append(title)
        return [
            state.factory.action_completed(
                action_id=action_id,
                kind="warning",
                title=title,
                ok=True,
                level="warning",
            )
        ]

    def _plan_thread_note(
        self, state: CodexRunState, thread_id: str
    ) -> list[UntetherEvent]:
        from .codex_app_server import _PLAN_THREADS

        if thread_id not in _PLAN_THREADS:
            return []
        logger.info("codex.exec.plan_mode_stuck", thread_id=thread_id)
        return self._cannot_write_note(state, "codex.plan_thread", _PLAN_THREAD_NOTE)

    def _read_only_thread_note(
        self, state: CodexRunState, thread_id: str
    ) -> list[UntetherEvent]:
        """The ⚠️ row of a non-Safe run on a read-only thread: Safe last ran it
        (#1521), or it was resumed where Codex doesn't trust the folder (#1866,
        once per folder)."""
        if self._permission_mode() == CODEX_SAFE_PERMISSION_MODE:
            _READ_ONLY_THREADS.add(thread_id)
            return []
        title = _READ_ONLY_THREAD_NOTE
        key, problem = state.folder_check or ((_run_folder(),), None)
        if problem is not None:
            _RESTRICTED_THREADS[thread_id] = (key, problem)
            _UNTRUSTED_THREADS.setdefault(thread_id, set())
        if (told := _UNTRUSTED_THREADS.get(thread_id)) is not None:
            if key[0] in told:
                return []
            told.add(key[0])
            if problem is None:
                title = _STILL_READ_ONLY_NOTE
            elif problem == "untrusted":
                title = _UNTRUSTED_THREAD_NOTE
            elif problem == "configured":
                title = _CONFIGURED_READ_ONLY_NOTE
            else:
                why = _UNREADABLE_WHY.get(problem, "reading its config failed")
                title = _UNREADABLE_TRUST_NOTE.format(why)
        elif thread_id not in _READ_ONLY_THREADS:
            return []
        return self._cannot_write_note(state, "codex.read_only_thread", title)

    def env(self, *, state: Any) -> dict[str, str] | None:
        """#1241: the allowlisted env, not Untether's whole service env.
        Codex's own ``shell_environment_policy`` stays the user's second layer."""
        return codex_child_env()

    @staticmethod
    def _untrusted_usage(
        state: CodexRunState, usage: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """#1240: rows aren't kept in the final, so the bridge's footer line
        reads this flag from ``usage["project_config_untrusted"]``, and #1551
        the notes from ``usage["session_notes"]`` (the run's first final only)."""
        if state.session_notes:
            usage = {**(usage or {}), "session_notes": state.session_notes}
            state.session_notes = []
        if not state.untrusted_project_config:
            return usage
        return {**(usage or {}), "project_config_untrusted": True}

    def _read_only_unattended(
        self, usage: dict[str, Any] | None, label: str | None
    ) -> dict[str, Any] | None:
        """#1525: an unattended run on a read-only tier (*label*: Safe, Ask
        before writes) has approval ``never``, so nothing is denied and the
        #835 footer never fires. Mark it ``read_only`` (the bridge shows it
        once per trigger) and give Codex's own remedy, not Claude's modes."""
        run_options = get_run_options()
        trigger = run_options.unattended_trigger if run_options else None
        if not trigger or label is None:
            return usage
        from ..utils import antigravity_plan

        out = dict(usage or {})
        raw = dict(out.get("unattended") or {})
        raw.setdefault("trigger", trigger)
        raw.setdefault("mode", self._permission_mode())
        raw.setdefault("denied", {})
        raw["read_only"] = label
        if "hint" in raw:
            pass  # #1882: a question; a looser mode wouldn't answer it
        elif trigger.startswith(WEBHOOK_TRIGGER_PREFIX):
            raw["hint"] = antigravity_plan.unattended_hint(
                trigger, permission_mode_source(run_options), engine=ENGINE
            )
        else:
            raw["hint"] = (
                'set permission_mode = "auto" on the cron to let it make changes'
            )
        out["unattended"] = raw
        return out

    async def pause_goal(
        self, session_id: str, *, gone: bool = False, known: bool = False
    ) -> bool | None:
        """#1980: pause the thread's goal: True when it is, None when there is
        none to pause, False when that failed or (``gone`` unset) has to wait
        until the run's process is ``gone``: exec takes no requests. ``known``:
        it has had one, so a read that fails is a failure."""
        if not gone:
            return False
        from . import codex_reads

        try:
            paused = await codex_reads.pause_goal(self, session_id)
        except codex_reads.CodexReadError as exc:
            logger.warning(
                "codex.goal.unknown", session_id=session_id, error=exc.kind, known=known
            )
            return False if known else None
        logger.info("codex.goal.stopped", session_id=session_id, paused=paused)
        return paused

    # One line can be up to 10 MB (``utils.streams``).
    _READ_AHEAD_BYTES: int = 16 * 1024 * 1024
    # #1933: how long Codex may do nothing but wait for an answer. The long one
    # is for what may be work: silence (a 4,000-word answer: 150 s), or a timer
    # after it worked on something since it asked (it may look at that again
    # after each timer). Better a long wait than an answer that's cut off.
    _QUESTION_WAIT_S: float = 15.0
    _QUESTION_WAIT_LONG_S: float = 900.0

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
        """#1746: while a goal is active ``codex exec`` (0.178.0 and later)
        starts more turns by itself, so read to EOF, not to the first
        ``turn.completed``; a later turn is a TurnEvent segment. The #505
        guard is the base watchdog's post-exit drain (``followup_turns``).

        Lines are read ahead of the consumer: it pauses while an answer is
        delivered, and Codex can finish the goal and exit meanwhile, after
        which the drain closes stdout. Past ``_READ_AHEAD_BYTES`` it waits for
        the consumer, so Codex's own writes block instead of using our memory.

        #1933: a run that only waits for an answer nobody can give is ended,
        with the question as its answer."""
        stream.followup_turns = stream.starts_own_turns = True
        held = 0
        room = anyio.Event()
        send, receive = anyio.create_memory_object_stream[bytes | Exception](math.inf)

        options, turns = get_run_options(), 0

        async def read_ahead() -> None:
            nonlocal held, room, turns
            async with send:
                try:
                    async for raw_line in self.iter_json_lines(stdout):
                        if _starts_turn(raw_line):
                            turns += 1
                            stream.own_turn_started = turns > 1
                            # #1981: here, as the consumer may be busy sending.
                            if turns > 1 and (mode := stricter_mode_now(options)):
                                logger.info("codex.goal.stricter_mode", mode=mode)
                                await self._stop_process(pid)
                                state.goal_mode = mode
                                break
                        held += len(raw_line)
                        send.send_nowait(raw_line)
                        if held > self._READ_AHEAD_BYTES:
                            room = anyio.Event()
                            stream.stdout_paused = True
                            await room.wait()
                            stream.stdout_paused = False
                except Exception as exc:  # noqa: BLE001 — raised in the consumer
                    send.send_nowait(exc)
            stream.stdout_eof = True

        async with anyio.create_task_group() as tg:
            tg.start_soon(read_ahead)
            async with receive:
                while True:
                    wait = state.question_wait
                    left = self._question_wait_left(state)
                    if left is not None:
                        if not wait.shown:
                            left = min(left, self._QUESTION_WAIT_S)
                        # Lines already read come first, however long the
                        # consumer paused.
                        left = max(left, 1.0)
                    try:
                        with anyio.move_on_after(left) as quiet:
                            raw_line = await receive.receive()
                    except anyio.EndOfStream:
                        break
                    if quiet.cancelled_caught:
                        if (self._question_wait_left(state) or 0) > 0:
                            if not wait.shown:
                                wait.shown = True
                                for evt in self._question_row(state):
                                    yield evt
                            continue
                        tg.start_soon(self._stop_process, pid)
                        yield self._end_on_question(stream, state, resume, pid)
                        continue
                    if isinstance(raw_line, Exception):
                        raise raw_line
                    held -= len(raw_line)
                    if held <= self._READ_AHEAD_BYTES // 2:
                        room.set()
                    for evt in self._handle_jsonl_line(
                        raw_line=raw_line,
                        stream=stream,
                        state=state,
                        resume=resume,
                        logger=logger,
                        pid=pid,
                    ):
                        if state.live_mode:
                            # Published only once a goal turn exists: a run of
                            # one turn looks to the bridge as it always has.
                            stream.engine_state = state
                        yield evt
        if state.live_mode and state.turn_open:
            yield self._goal_turn_completed(
                state,
                ok=False,
                error=f"{self.process_label} exited before the turn finished",
            )
        if state.goal_mode is not None:
            stream.engine_state = state
            for evt in await self._goal_stopped_for_mode(state):
                yield evt

    async def _goal_stopped_for_mode(self, state: CodexRunState) -> list[UntetherEvent]:
        """#1981: the goal's next turn began in the mode this process was started
        with, so Codex was stopped. Pause the goal, and tell the chat."""
        from .codex_reads import goal_notice

        resume = state.factory.resume
        paused = await self.pause_goal(resume.value, gone=True) if resume else None
        opened = state.factory.turn_started(turn=state.completed_turns + 1)
        state.live_mode = True
        state.final_answer = goal_notice(bool(paused), state.goal_mode)
        return [opened, self._goal_turn_completed(state, ok=True)]

    async def _stop_process(self, pid: int) -> None:
        """Exec has no request that ends a turn; on SIGTERM it saves the thread
        and quits, as on /cancel."""
        signal_pid_group(pid, signal.SIGTERM)
        for _ in range(int(self._KILL_ESCALATION_S / 0.05)):
            if not _pid_alive(pid):
                return
            await anyio.sleep(0.05)
        signal_pid_group(pid, signal.SIGKILL)

    def _question_wait_left(self, state: CodexRunState) -> float | None:
        return state.question_wait.left(
            time.monotonic(),
            idle_s=self._QUESTION_WAIT_S,
            long_s=self._QUESTION_WAIT_LONG_S,
        )

    @staticmethod
    def _question_row(state: CodexRunState) -> list[UntetherEvent]:
        """What Codex asked, on the card: it may be waiting for the answer, and
        exec shows a question only at the end."""
        text = (state.final_answer or "").strip()
        question = " ".join(text.split())
        # A resumed run shows no question tool: it may be a slow end of the turn.
        # Codex puts the options of a question below it, one "- " line each.
        guess = state.resumed or not state.turn_questions
        options = any(
            asked.rstrip().rpartition("\n")[2].startswith("- ")
            for asked in (text, *state.turn_questions)
        )
        if guess and "?" not in text and not options:
            return []
        return [
            state.factory.action_completed(
                action_id="codex.question",
                kind="note",
                title="❓ Codex asked (reply once it ends, or after /cancel): "
                + question,
                ok=True,
            )
        ]

    def _end_on_question(
        self,
        stream: JsonlStreamState,
        state: CodexRunState,
        resume: ResumeToken | None,
        pid: int,
    ) -> UntetherEvent:
        """#1933: the result of a turn that only waits for an answer."""
        logger.info(
            "codex.exec.question_wait_ended",
            pid=pid,
            questions=len(state.turn_questions),
            worked=state.question_wait.worked,
        )
        state.question_wait.turn_edge()
        state.session_notes.append(_QUESTION_WAIT_NOTE)
        usage = self._exec_usage(state, None)
        if state.completed_turns:
            return self._goal_turn_completed(state, ok=True, usage=usage)
        state.completed_turns += 1
        stream.did_emit_completed = True
        event = state.factory.completed_ok(
            answer=state.final_answer or "",
            resume=stream.found_session or resume,
            usage=usage,
        )
        self._log_completed_event(
            logger=logger, pid=pid, event=event, source="question_wait"
        )
        return event

    def _goal_turn_completed(
        self,
        state: CodexRunState,
        *,
        ok: bool,
        error: str | None = None,
        usage: dict[str, Any] | None = None,
    ) -> UntetherEvent:
        state.turn_open = False
        state.completed_turns += 1
        return state.factory.turn_completed(
            turn=state.completed_turns,
            ok=ok,
            answer=state.final_answer or "",
            error=error,
            usage=usage,
        )

    def _translate_goal_turn(
        self, data: codex_schema.ThreadEvent, state: CodexRunState
    ) -> list[UntetherEvent] | None:
        """#1746: the turn boundaries after the run's first turn, and
        nothing between them; None = an event inside a turn."""
        match data:
            case codex_schema.TurnStarted():
                state.live_mode = state.turn_open = True
                state.final_answer = None
                state.turn_agent_messages.clear()
                state.turn_questions.clear()
                turn = state.completed_turns + 1
                logger.info("codex.exec.goal_turn_started", turn=turn)
                return [state.factory.turn_started(turn=turn)]
            case _ if not state.turn_open:
                if isinstance(data, codex_schema.ItemCompleted) and isinstance(
                    data.item, codex_schema.ErrorItem
                ):
                    # e.g. "Timed out waiting for the next goal turn to start."
                    logger.warning(
                        "codex.exec.warning_after_turn", message=data.item.message
                    )
                return []
            case codex_schema.TurnCompleted(usage=usage):
                return [
                    self._goal_turn_completed(
                        state, ok=True, usage=self._exec_usage(state, usage)
                    )
                ]
            case codex_schema.TurnFailed(error=error):
                return [self._goal_turn_completed(state, ok=False, error=error.message)]
        return None

    def _exec_usage(
        self, state: CodexRunState, turn_usage: codex_schema.Usage | None
    ) -> dict[str, Any] | None:
        # #1746: the process's first turn reports the thread's total and each
        # later one only its own use, so their sum is the total that
        # ``usage_scope`` promises.
        for key, value in (msgspec.to_builtins(turn_usage) or {}).items():
            state.usage_total[key] = state.usage_total.get(key, 0) + (value or 0)
        usage: dict[str, Any] | None = dict(state.usage_total) or None
        safe = self._permission_mode() == CODEX_SAFE_PERMISSION_MODE
        usage = self._read_only_unattended(usage, "safe" if safe else None)
        return self._untrusted_usage(state, usage)

    def start_run(
        self,
        prompt: str,
        resume: ResumeToken | None,
        *,
        state: CodexRunState,
    ) -> None:
        pass

    def decode_jsonl(self, *, line: bytes) -> codex_schema.ThreadEvent:
        return codex_schema.decode_event(line)

    def decode_error_events(
        self,
        *,
        raw: str,
        line: str,
        error: Exception,
        state: CodexRunState,
    ) -> list[UntetherEvent]:
        if isinstance(error, msgspec.DecodeError):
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

    def pipes_error_message(self) -> str:
        return f"{self.process_label} failed to open subprocess pipes"

    def translate(
        self,
        data: codex_schema.ThreadEvent,
        *,
        state: CodexRunState,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
    ) -> list[UntetherEvent]:
        factory = state.factory
        if isinstance(
            data,
            codex_schema.ItemStarted
            | codex_schema.ItemUpdated
            | codex_schema.ItemCompleted,
        ):
            state.question_wait.note(
                data.item,
                started=not isinstance(data, codex_schema.ItemCompleted),
                now=time.monotonic(),
            )
        elif isinstance(
            data,
            codex_schema.TurnStarted
            | codex_schema.TurnCompleted
            | codex_schema.TurnFailed,
        ):
            state.question_wait.turn_edge()
        state.question_wait.quiet_since = time.monotonic()  # also a reconnect
        if state.completed_turns:
            goal_events = self._translate_goal_turn(data, state)
            if goal_events is not None:
                return goal_events
        match data:
            case codex_schema.StreamError(message=message):
                reconnect = _parse_reconnect_message(message)
                if reconnect is not None:
                    attempt, max_attempts = reconnect
                    phase: ActionPhase = "started" if attempt <= 1 else "updated"
                    return [
                        factory.action(
                            phase=phase,
                            action_id="codex.reconnect",
                            kind="note",
                            title=message,
                            detail={"attempt": attempt, "max": max_attempts},
                            level="info",
                        )
                    ]
                return [self.note_event(message, state=state, ok=False)]
            case codex_schema.TurnFailed(error=error):
                resume_for_completed = found_session or resume
                state.completed_turns += 1
                return [
                    *self._untrusted_note(state),
                    *self._late_model_meta(state, found_session),
                    factory.completed_error(
                        error=error.message,
                        answer=state.final_answer or "",
                        resume=resume_for_completed,
                        usage=self._untrusted_usage(state, None),
                    ),
                ]
            case codex_schema.TurnStarted():
                action_id = f"turn_{state.turn_index}"
                state.turn_index += 1
                state.final_answer = None
                state.turn_agent_messages.clear()
                state.turn_questions.clear()
                return [
                    factory.action_started(
                        action_id=action_id,
                        kind="turn",
                        title="turn started",
                    )
                ]
            case codex_schema.TurnCompleted(usage=usage):
                resume_for_completed = found_session or resume
                state.completed_turns += 1
                return [
                    *self._untrusted_note(state),
                    *self._late_model_meta(state, found_session),
                    factory.completed_ok(
                        answer=state.final_answer or "",
                        resume=resume_for_completed,
                        usage=self._exec_usage(state, usage),
                    ),
                ]
            case codex_schema.ItemCompleted(
                item=codex_schema.AgentMessageItem(text=text, phase=message_phase)
            ):
                state.turn_agent_messages.append(
                    _AgentMessageSummary(text=text, phase=message_phase)
                )
                if state.resumed:
                    # A final answer that didn't end the turn was a question.
                    state.turn_questions = [
                        message.text.strip()
                        for message in state.turn_agent_messages
                        if message.phase == "final_answer"
                    ][:-1]
                selected = _select_final_answer(state.turn_agent_messages)
                if selected is not None:
                    for question in reversed(state.turn_questions):
                        if question not in selected:
                            selected = f"{question}\n\n{selected}"
                    state.final_answer = selected
                if len(state.turn_agent_messages) > 1:
                    logger.debug("codex.multiple_agent_messages")
            case codex_schema.ItemCompleted(
                item=codex_schema.UnknownItem(
                    item_type="tool_call",
                    payload={"tool": "request_user_input_async"},
                )
            ) if state.turn_agent_messages:
                # Exec prints the question as the message just before this.
                question = state.turn_agent_messages[-1].text.strip()
                state.turn_questions.append(question)
                if question not in (state.final_answer or ""):  # as commentary
                    state.final_answer = "\n\n".join(
                        filter(None, (state.final_answer, question))
                    )
            case codex_schema.ItemCompleted(
                item=codex_schema.ErrorItem(message=message)
            ):
                if message in state.seen_warnings:
                    return []
                state.seen_warnings.add(message)
            case _:
                pass

        # Build meta from run options. #1360: exec JSON never names the model,
        # so the footer shows the chat's override, else the model Codex's own
        # config/catalogue resolves to (cached read), else no model at all —
        # never a guess.
        meta: dict[str, Any] = {}
        run_options = get_run_options()
        model = (run_options.model if run_options is not None else None) or self.model
        if model is None and isinstance(data, codex_schema.ThreadStarted):
            model = state.resume_model if state.resumed else self._codex_config_model()
        if model:
            meta["model"] = str(model)
            if isinstance(data, codex_schema.ThreadStarted):
                state.model_shown = True
        if run_options is not None and run_options.reasoning:
            meta["effort"] = run_options.reasoning
        if self._permission_mode() == CODEX_SAFE_PERMISSION_MODE:
            meta["permissionMode"] = CODEX_SAFE_PERMISSION_MODE

        events = translate_codex_event(
            data,
            title=self.session_title,
            factory=factory,
            meta=meta or None,
        )
        if isinstance(data, codex_schema.ThreadStarted):
            # #1240: the row goes right after StartedEvent (3-event contract).
            events.extend(self._untrusted_note(state))
            events.extend(self._plan_thread_note(state, data.thread_id))
            events.extend(self._read_only_thread_note(state, data.thread_id))
        return events

    def process_error_events(
        self,
        rc: int,
        *,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
        state: CodexRunState,
        stderr_lines: list[str] | None = None,
    ) -> list[UntetherEvent]:
        parts = [f"{self.process_label} failed ({_rc_label(rc)})."]
        session = _session_label(found_session, resume)
        if session:
            parts.append(f"session: {session}")
        excerpt = _stderr_excerpt(stderr_lines)
        if excerpt:
            parts.append(excerpt)
        message = "\n".join(parts)
        argv_error = _clap_argv_error_line(stderr_lines) if rc == 2 else None
        if argv_error is not None:
            logger.error(
                "codex.argv.rejected",
                rc=rc,
                first_error_line=argv_error,
                args=state.argv,
            )
        logger.error(
            "codex.process.failed",
            rc=rc,
            session_id=found_session.value if found_session else None,
        )
        resume_for_completed = found_session or resume
        return [
            self.note_event(
                message,
                state=state,
                ok=False,
            ),
            state.factory.completed_error(
                error=message,
                answer=state.final_answer or "",
                resume=resume_for_completed,
                usage=self._untrusted_usage(state, None),
            ),
        ]

    def stream_end_events(
        self,
        *,
        resume: ResumeToken | None,
        found_session: ResumeToken | None,
        state: CodexRunState,
        stderr_lines: list[str] | None = None,
    ) -> list[UntetherEvent]:
        if not found_session:
            logger.warning("codex.stream.no_session")
            parts = ["codex exec finished but no session_id/thread_id was captured"]
            session = _session_label(None, resume)
            if session:
                parts.append(f"session: {session}")
            message = "\n".join(parts)
            resume_for_completed = resume
            return [
                state.factory.completed_error(
                    error=message,
                    answer=state.final_answer or "",
                    resume=resume_for_completed,
                )
            ]
        logger.info("codex.session.completed", resume=found_session.value)
        return [
            state.factory.completed_ok(
                answer=state.final_answer or "",
                resume=found_session,
                usage=self._untrusted_usage(state, None),
            )
        ]


def build_runner(config: EngineConfig, config_path: Path) -> Runner:
    codex_cmd = "codex"

    extra_args_value = config.get("extra_args")
    if extra_args_value is None:
        extra_args = ["-c", "notify=[]"]
    elif isinstance(extra_args_value, list) and all(
        isinstance(item, str) for item in extra_args_value
    ):
        extra_args = list(extra_args_value)
    else:
        logger.warning(
            "codex.config.invalid",
            error="extra_args must be a list of strings",
            config_path=str(config_path),
        )
        raise ConfigError(
            f"Invalid `codex.extra_args` in {config_path}; expected a list of strings."
        )

    # #962: install-wide transport; exec stays the default (DEC-2).
    transport = config.get("transport", "exec")
    if transport not in ("exec", "app-server"):
        logger.warning(
            "codex.config.invalid",
            error="transport must be exec or app-server",
            config_path=str(config_path),
        )
        raise ConfigError(
            f'Invalid `codex.transport` in {config_path}; expected "exec" or'
            ' "app-server".'
        )
    app_server = transport == "app-server"

    blocked = find_blocked_codex_args(extra_args)
    if app_server:
        blocked = dedupe_hits([*blocked, *find_non_app_server_args(extra_args)])
    if blocked:
        # Flag names only — never the values (a `-c` value can hold a secret).
        logger.warning(
            "codex.config.invalid",
            error="blocked extra_args flag",
            flags=[hit.flag for hit in blocked],
            categories=[hit.category for hit in blocked],
            config_path=str(config_path),
        )
        raise BlockedExtraArgsError(format_blocked("codex", config_path, blocked))

    title = "Codex"
    profile_value = config.get("profile")
    if profile_value and app_server:
        # DEC-19: `codex app-server` has no --profile; don't guess a mapping.
        logger.warning(
            "codex.config.invalid",
            error="profile is not supported on the app-server transport",
            config_path=str(config_path),
        )
        raise ConfigError(
            f"Invalid `codex.profile` in {config_path}: `codex app-server` has no"
            ' `--profile`. Remove it, or use `transport = "exec"`.'
        )
    if profile_value:
        if not isinstance(profile_value, str):
            logger.warning(
                "codex.config.invalid",
                error="profile must be a string",
                config_path=str(config_path),
            )
            raise ConfigError(
                f"Invalid `codex.profile` in {config_path}; expected a string."
            )
        extra_args.extend(["--profile", profile_value])
        title = profile_value

    from . import codex_app_server  # imports this module

    # #964: steer needs app-server; exec keeps "Steer isn't supported".
    codex_app_server.APP_SERVER_ACTIVE = app_server
    # #1450: a live session spawned with other extra_args is respawned.
    codex_app_server.SPAWN_EXTRA_ARGS = tuple(extra_args)
    if app_server:
        runner = codex_app_server.CodexAppServerRunner(
            codex_cmd=codex_cmd, extra_args=extra_args
        )
        runner.keep_live = True  # #964-3b: live sessions (per run, per settings)
        return runner
    return CodexRunner(codex_cmd=codex_cmd, extra_args=extra_args, title=title)


BACKEND = EngineBackend(
    id="codex",
    build_runner=build_runner,
    install_cmd="npm install -g @openai/codex",
    # #419: turn.completed.usage is the thread's total, across exec resume.
    usage_scope={"tokens": "thread_cumulative"},
)
