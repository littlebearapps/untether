"""Allowlist-based env filter for engine subprocesses (#198, #409).

Background
----------

Until #198 the Claude and Pi runners spawned their subprocesses with
``env = dict(os.environ)`` — effectively handing the engine every
environment variable available to Untether, including arbitrary third-
party tokens the user happened to have set (AWS, Digital Ocean, Stripe,
internal company tools, etc.). That's fine when the user controls the
engine end-to-end, but it enlarges the blast radius of any tool-call
that exfiltrates process env (``Bash`` with ``env``, a crafted MCP,
etc.).

This module replaces the broad copy with an allowlist: only vars that a
Claude-style CLI / MCP / locale-sensitive tool actually needs are
forwarded. Everything else (including tokens from unrelated apps) is
dropped.

Scope of this change
--------------------

Claude and Pi opted in via :func:`filtered_env` in v0.35.2, Antigravity
with #558, Codex and OpenCode with #1241, and the deprecated Gemini and AMP
runners with #1354. No runner inherits the parent environment any more.

Extending the allowlist
-----------------------

There are two ways to extend the allowlist:

1. **Built-in defaults** (this module). Add the variable to
   ``_EXACT_ALLOW`` or ``_PREFIX_ALLOW``, ship a test in
   ``tests/test_env_policy.py``, and run the integration suite. Use
   this for vars that *every* user is likely to need.

2. **Per-deployment config** (#409). Set
   ``[security] env_extra_allow = [...]`` and
   ``env_extra_prefix_allow = [...]`` in ``untether.toml``. The
   runners pass these through to :func:`filtered_env` so the user
   doesn't need to fork or vendor-patch this module to thread a
   credential-manager token (``OP_SERVICE_ACCOUNT_TOKEN``,
   ``DOPPLER_TOKEN``, ``VAULT_*``, etc.) to engine subprocesses.

The set of NAMESPACE prefixes is deliberately narrow — add another
default prefix only when there's a clear family of vars (e.g. all
``XDG_*``). User-defined extras are filtered to the same name shape.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING

from ..logging import get_logger

if TYPE_CHECKING:
    from ..context import RunContext

logger = get_logger(__name__)

# Exact-match allowlist. One entry per variable.
_EXACT_ALLOW: frozenset[str] = frozenset(
    {
        # OS essentials — spawning a subprocess without these breaks
        # basic shelling, path resolution, and tooling output.
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TMPDIR",
        "TMP",
        "TEMP",
        "TZ",
        # CLI UX — tools that respect these render nicely for both
        # humans and our JSONL parser (which expects no ANSI).
        "NO_COLOR",
        "CI",
        "FORCE_COLOR",
        "COLORTERM",
        "CLICOLOR",
        "CLICOLOR_FORCE",
        # XDG — config/state/cache roots. Engines and MCPs use these
        # to locate credentials files, session state, caches.
        "XDG_RUNTIME_DIR",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "XDG_STATE_HOME",
        # Language runtimes — Python/Node need these for module
        # resolution and dynamic linker lookup on Linux/macOS.
        "PYTHONPATH",
        "PYTHONUNBUFFERED",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONIOENCODING",
        "NODE_PATH",
        "NODE_OPTIONS",
        "LD_LIBRARY_PATH",
        "DYLD_LIBRARY_PATH",
        "DYLD_FALLBACK_LIBRARY_PATH",
        # Git / SSH — engines call git + ssh for commits and auth.
        "SSH_AUTH_SOCK",
        "SSH_AGENT_PID",
        "GIT_CONFIG_GLOBAL",
        "GIT_SSH_COMMAND",
        # Cloud / AI provider keys. Claude / Codex / Gemini / OpenCode
        # / AMP each need their own; list all of them here rather than
        # per-engine so ``filtered_env`` is a single source of truth.
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_ORG_ID",
        "OPENAI_PROJECT_ID",
        "GOOGLE_API_KEY",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_CLOUD_LOCATION",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GEMINI_API_KEY",
        "XAI_API_KEY",
        "GROQ_API_KEY",
        "CEREBRAS_API_KEY",
        "DEEPSEEK_API_KEY",
        "MISTRAL_API_KEY",
        "FIREWORKS_API_KEY",
        # GitHub — used by CLI tooling inside agents (gh, git push).
        "GITHUB_TOKEN",
        "GITHUB_PERSONAL_ACCESS_TOKEN",
        "GH_TOKEN",
        # Cloudflare — for MCP servers accessing CF APIs.
        "CLOUDFLARE_API_TOKEN",
        "CLOUDFLARE_ACCOUNT_ID",
        # Bitwarden Secrets Manager — used by MCP bash wrappers that
        # call `kc_get` / `bws secret` to materialise per-project
        # credentials (Trello, Jina, Pal, etc.). See issue #409.
        "BWS_ACCESS_TOKEN",
        # Untether-set markers — Claude hooks look for UNTETHER_SESSION.
        "UNTETHER_SESSION",
        # direnv-provided workspace context.
        "PROJECT_ROOT",
        "DIRENV_DIR",
    }
)

# Prefix allowlist. A variable passes the filter when its name starts
# with one of these prefixes. Use for families of related keys that
# would otherwise require dozens of individual entries (MCP tool
# timeouts, Claude CLI knobs, etc.).
_PREFIX_ALLOW: tuple[str, ...] = (
    "CLAUDE_",  # CLAUDE_ENABLE_STREAM_WATCHDOG, CLAUDE_STREAM_IDLE_TIMEOUT_MS, ...
    "CLAUDE_CODE_",  # upstream flags like CLAUDE_CODE_ENABLE_TELEMETRY
    "MCP_",  # MCP_TOOL_TIMEOUT, MCP_SERVER_*, ...
    "MAX_MCP_",  # MAX_MCP_OUTPUT_TOKENS (upstream env name)
    "LC_",  # LC_NUMERIC, LC_TIME, ... locale variants
    "UV_",  # uv-managed Python env
    "NPM_",  # NPM_CONFIG_*, NPM_TOKEN for private registries
    "PNPM_",  # pnpm-managed Node env
    "NODE_",  # NODE_TLS_REJECT_UNAUTHORIZED (for corp CAs), etc.
    "PIP_",  # PIP_INDEX_URL, PIP_EXTRA_INDEX_URL for private PyPI
    "UNTETHER_",  # Untether's own env markers (forward-compat)
)


#: #1241 (D3): proxy and custom-CA names, passed as per-engine extras by
#: Codex (and OpenCode) only, so Claude/Pi/agy envs are unchanged. Codex
#: 0.170.0 ``PROXY_ENV_KEYS`` / ``NO_PROXY_ENV_KEYS`` / ``CUSTOM_CA_ENV_KEYS``
#: plus ``SSL_CERT_DIR`` (in its binary); ``NODE_EXTRA_CA_CERTS``,
#: ``PIP_CERT`` and ``NPM_CONFIG_CAFILE`` already pass by prefix.
NETWORK_ENV_NAMES: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "GIT_SSL_CAINFO",
    "CARGO_HTTP_CAINFO",
    "BUNDLE_SSL_CA_CERT",
    "npm_config_cafile",
)


#: #1601: every ``secret_env`` name any ``[triggers]`` block has named since
#: start-up. One such as ``UNTETHER_GH_SECRET`` passes the prefix allowlist,
#: so it reached the engine and let an agent sign or authorise webhook calls
#: itself. Never allowed, whatever the allowlist or ``[security]
#: env_extra_allow`` says. Sticky: a name stays withheld until restart, since
#: the variable stays in Untether's environment after its webhook goes.
_SECRET_ENV_NAMES: frozenset[str] = frozenset()


def _builtin_allowed(name: str) -> bool:
    if name in _EXACT_ALLOW:
        return True
    return any(name.startswith(prefix) for prefix in _PREFIX_ALLOW)


def withhold_secret_env(names: Iterable[str]) -> None:
    """Add *names* (webhook secret variables) to the names no engine ever
    gets (#1601). Warns once per name when the built-in allowlist or
    ``env_extra_allow`` would have passed it."""
    global _SECRET_ENV_NAMES
    new = frozenset(names) - _SECRET_ENV_NAMES
    if not new:
        return
    extra_exact, extra_prefix = load_env_extras()
    for name in sorted(new):
        if _builtin_allowed(name):
            via = "built-in allowlist"
        elif name in extra_exact or name.startswith(tuple(extra_prefix)):
            via = "env_extra_allow"
        else:
            continue
        logger.warning(
            "env_policy.secret_env_allowlisted",
            name=name,
            via=via,
            note="this webhook secret's name would pass the engine env "
            "allowlist; Untether withholds it from engines",
        )
    _SECRET_ENV_NAMES = _SECRET_ENV_NAMES | new


def is_allowed(name: str) -> bool:
    """Return True if ``name`` is in the engine-subprocess env allowlist.

    Public predicate shared by :func:`filtered_env` and
    :mod:`untether.utils.env_audit` so the allowlist remains a single
    source of truth. Promoted from the previous private ``_is_allowed``.
    """
    if name in _SECRET_ENV_NAMES:
        return False
    return _builtin_allowed(name)


def is_allowed_with_extras(
    name: str,
    *,
    extra_exact: Iterable[str] = (),
    extra_prefix: Iterable[str] = (),
) -> bool:
    """Like :func:`is_allowed` but also honours per-deployment user extras (#409).

    ``extra_exact`` and ``extra_prefix`` come from
    ``[security] env_extra_allow`` / ``env_extra_prefix_allow`` in
    ``untether.toml``. The audit module passes them through so live-
    process audits don't false-flag user-allowed names as leaks.
    """
    if name in _SECRET_ENV_NAMES:
        return False
    if is_allowed(name):
        return True
    if name in frozenset(extra_exact):
        return True
    return any(name.startswith(prefix) for prefix in extra_prefix)


# Back-compat alias for any external importers that depended on the
# previously-private name. Safe to remove once we've audited all consumers.
_is_allowed = is_allowed


def filtered_env(
    source: Mapping[str, str] | None = None,
    *,
    extra_allow: Iterable[str] = (),
    extra_prefix: Iterable[str] = (),
) -> dict[str, str]:
    """Return a filtered copy of `source` containing only allowlisted keys.

    Parameters
    ----------
    source : Mapping[str, str] | None
        Environment to filter. Defaults to ``os.environ`` when *None*.
    extra_allow : Iterable[str]
        Additional exact variable names to allow for this call (e.g.
        per-engine / per-site keys that don't belong in the global set).
    extra_prefix : Iterable[str]
        Additional name prefixes to allow (#409 — surfaces
        ``[security] env_extra_prefix_allow`` so users can pass through
        credential-manager families like ``VAULT_*``).

    Returns
    -------
    dict[str, str]
        New dict containing only names that satisfy the allowlist.
    """
    if source is None:
        source = os.environ
    extras_exact = frozenset(extra_allow)
    extras_prefix = tuple(extra_prefix)
    return {
        k: v
        for k, v in source.items()
        if is_allowed_with_extras(
            k, extra_exact=extras_exact, extra_prefix=extras_prefix
        )
    }


def load_env_extras() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Read ``[security] env_extra_allow`` / ``env_extra_prefix_allow`` (#409).

    Returns ``(extra_exact, extra_prefix)``. Best-effort: config errors must
    never block a run, so any failure falls back to ``((), ())``.

    Scope note: Antigravity opts in through this helper (#558). Claude and
    Pi still carry their own private copies (``_load_env_extras``); folding
    them onto this one is a later dedupe.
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


# Module-level latch so we emit `env_policy.user_extension` at most once
# per process even if multiple runners (Claude + Pi) call it. Reset is
# only useful in tests; expose the underlying flag via _RESET_LOG_LATCH.
_extension_logged = False


def log_user_extensions_once(
    extra_exact: Iterable[str] = (),
    extra_prefix: Iterable[str] = (),
) -> None:
    """Emit a single INFO log naming user-supplied env-policy extras (#409).

    Idempotent — re-invocations after the first non-empty call are
    no-ops so journalctl shows one record per process per restart, not
    one per spawned subprocess.
    """
    global _extension_logged
    if _extension_logged:
        return
    exact = sorted(set(extra_exact))
    prefix = sorted(set(extra_prefix))
    if not exact and not prefix:
        return
    logger.info(
        "env_policy.user_extension",
        extra_exact=exact,
        extra_prefix=prefix,
        hint=(
            "user-extended subprocess env allowlist via "
            "[security] env_extra_allow / env_extra_prefix_allow"
        ),
    )
    _extension_logged = True


_dropped_logged: set[str] = set()


def log_dropped_once(
    engine: str, source: Mapping[str, str], kept: Mapping[str, str]
) -> None:
    """INFO-log the names (never values) the filter removed, once per engine
    per process (#1241), so a user can see what to add to ``env_extra_allow``."""
    if engine in _dropped_logged:
        return
    names = sorted(set(source) - set(kept))
    if not names:
        return
    _dropped_logged.add(engine)
    logger.info(
        "env_policy.dropped",
        engine=engine,
        names=names,
        hint="add a name to [security] env_extra_allow to pass it through",
    )


def _reset_log_latch_for_tests() -> None:
    """Clear the once-per-process log latches. Tests only."""
    global _extension_logged
    _extension_logged = False
    _dropped_logged.clear()


#: #1120: run identity exported to an unattended trigger run's child.
RUN_ID_ENV = "UNTETHER_RUN_ID"
TRIGGER_ENV = "UNTETHER_TRIGGER"
_RUN_ENV_NAMES = (RUN_ID_ENV, TRIGGER_ENV)
#: #1219: Untether's own config overrides (``UNTETHER__TRANSPORTS__TELEGRAM__
#: BOT_TOKEN`` and the like) are for Untether only; no engine gets them.
CONFIG_OVERRIDE_PREFIX = "UNTETHER__"


def _dropped(name: str) -> bool:
    return (
        name in _RUN_ENV_NAMES
        or name.startswith(CONFIG_OVERRIDE_PREFIX)
        or name in _SECRET_ENV_NAMES  # #1601
    )


def apply_run_env(
    env: Mapping[str, str] | None, context: RunContext | None
) -> dict[str, str] | None:
    """*env* with this run's identity vars (#1120), minus Untether's config
    overrides (#1219).

    ``env`` is a runner's ``env()`` result; ``None`` means "inherit the
    service env" (no shipped runner returns it since #1354). Inherited ``UNTETHER_RUN_ID`` /
    ``UNTETHER_TRIGGER`` are always dropped (``UNTETHER_*`` passes the
    filter), then assigned only for an unattended cron/webhook run, so a
    human turn or ``/at`` fire never carries a stale or borrowed identity.
    ``UNTETHER__*`` overrides (which can hold the bot token) are always
    dropped too.
    """
    from ..context import unattended_trigger

    source = unattended_trigger(context)
    current = os.environ if env is None else env
    if source is None and not any(_dropped(name) for name in current):
        return None if env is None else dict(env)
    out = {k: v for k, v in current.items() if not _dropped(k)}
    if source is not None:
        if context is not None and context.env:
            # #1121: a trigger's env adds names, never replaces one the
            # service passed (validation already refuses managed names).
            kept = [name for name, _ in context.env if name in out]
            for name, value in context.env:
                out.setdefault(name, value)
            logger.debug(
                "trigger.env_applied",
                trigger=source,
                names=[name for name, _ in context.env if name not in kept],
                not_overridden=kept or None,
            )
        out[TRIGGER_ENV] = source
        if context is not None and context.run_id:
            out[RUN_ID_ENV] = context.run_id
    return out


__all__ = [
    "NETWORK_ENV_NAMES",
    "apply_run_env",
    "filtered_env",
    "is_allowed",
    "is_allowed_with_extras",
    "load_env_extras",
    "log_dropped_once",
    "log_user_extensions_once",
]
