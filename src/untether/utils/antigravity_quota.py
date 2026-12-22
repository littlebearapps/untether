"""agy zero-token slash probes: ``agy -p /<command>`` (#558).

rc1 ships the shared runner (``run_agy_slash``), the cached ``-p /config``
sanity check (phase 02, REVIEW-2 M5), the on-demand ``/usage`` quota
(phase 04: ``get_quota`` → private 60 s cache → ``parse_quota`` /
``format_quota_html``) and the per-model effort list (phase 05, D29:
``agy_model_efforts`` when ``/config`` → Effort opens, ``peek_model_efforts``
for the runner). 13's ``-p /hooks`` precheck reuses ``run_agy_slash``. The
quota is fetched only when someone sends ``/usage`` and the effort list only
when the Effort page or `/reasoning` asks (#1700) — never before, during or after an agy run (D5,
REVIEW M8).

``run_agy_slash`` runs the guard first (#838), then agy through
``manage_subprocess`` (#590: new session + descendant-aware kill) with stdin
from ``/dev/null`` (no inherited TTY for agy's "paste the authorization code"
prompt), the runner's filtered env minus any ``UNTETHER_AGY_GATE*`` variable
(REVIEW-2 m10) and — unless a ``cwd`` is given — a fresh empty temp dir, so no project ``.agents/`` hooks or MCP servers load. Probe
P-H16 (whether ``-p /config`` in the project cwd starts project MCP servers)
hasn't run, so the config check stays in the temp dir: it sees agy's
user-level settings only.
"""

from __future__ import annotations

import hashlib
import html
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio

from ..logging import get_logger
from . import antigravity_argv
from .antigravity_redact import redact_agy_text
from .subprocess import manage_subprocess

if TYPE_CHECKING:
    from ..runners.antigravity import AntigravityRunner

logger = get_logger(__name__)

_MAX_OUTPUT_BYTES = 1024 * 1024
# rc3's hook gate passes its socket/token in these; a slash probe must never
# inherit them (REVIEW-2 m10).
_GATE_ENV_PREFIX = "UNTETHER_AGY_GATE"
_STDERR_LINE_MAX_BYTES = 8192
CONFIG_TTL_S = 3600.0
# A failed check is remembered briefly so a host where it keeps failing
# (timeout, signed out) doesn't pay the probe before every run.
CONFIG_FAILURE_TTL_S = 300.0


class AgySlashError(Exception):
    """A ``-p /<command>`` probe failed; ``kind`` is a short log tag."""

    def __init__(self, kind: str, detail: str | None = None) -> None:
        super().__init__(detail or kind)
        self.kind = kind
        # agy's own ``result.error`` when the command ended on one. Raw agy
        # text: parse it, never show or log it as is.
        self.result_error: str | None = None
        # ``unparseable`` only: agy's exit code and the end of its stderr
        # (raw too: redact before logging, #1507).
        self.rc: int | None = None
        self.stderr_tail: str | None = None


class AntigravityNotSignedIn(AgySlashError):
    def __init__(self) -> None:
        super().__init__("not_signed_in")


def _stderr_line_is_auth(line: str) -> bool:
    from ..runners.antigravity import stderr_kill_kind

    return stderr_kill_kind(line) == "auth"


async def _read_all(stream: Any, sink: bytearray) -> None:
    if stream is None:
        return
    async for chunk in stream:
        if len(sink) < _MAX_OUTPUT_BYTES:
            sink.extend(chunk[: _MAX_OUTPUT_BYTES - len(sink)])


async def _read_stderr(
    stream: Any, sink: bytearray, on_auth: anyio.CancelScope, flag: list[bool]
) -> None:
    """Collect stderr; cancel *on_auth* as soon as a line says agy wants a
    sign-in (D15: 1.2.x waited for a pasted code; the probe must not)."""
    if stream is None:
        return
    pending = b""
    overlong = False  # the current line outgrew the buffer: not an auth line
    async for chunk in stream:
        if len(sink) < _MAX_OUTPUT_BYTES:
            sink.extend(chunk[: _MAX_OUTPUT_BYTES - len(sink)])
        *lines, rest = (pending + chunk).split(b"\n")
        for line in lines:
            if not overlong and _stderr_line_is_auth(
                line.decode("utf-8", errors="replace")
            ):
                flag[0] = True
                on_auth.cancel()
                return
            overlong = False
        if len(rest) > _STDERR_LINE_MAX_BYTES:
            rest, overlong = b"", True
        pending = rest


def _command_data(stdout: bytes) -> dict[str, Any] | None:
    fallback: dict[str, Any] | None = None
    for raw in stdout.decode("utf-8", errors="replace").splitlines():
        start = raw.find("{")
        if start < 0:
            continue
        try:
            obj = json.loads(raw[start:])
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("event") == "command_result":
            data = (obj.get("command") or {}).get("data")
            if isinstance(data, dict):
                return data
        if obj.get("event") == "result" and fallback is None:
            data = ((obj.get("result") or {}).get("command") or {}).get("data")
            if isinstance(data, dict):
                fallback = data
    return fallback


_RESULT_ERROR_CHARS = 512
_STDERR_TAIL_BYTES = 4096


def _result_error(stdout: bytes) -> str | None:
    """The first ``result.error`` string in agy's output, cut short."""
    for raw in stdout.decode("utf-8", errors="replace").splitlines():
        start = raw.find("{")
        if start < 0:
            continue
        try:
            obj = json.loads(raw[start:])
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("event") == "result":
            error = (obj.get("result") or {}).get("error")
            if isinstance(error, str) and error:
                return error[:_RESULT_ERROR_CHARS]
    return None


async def run_agy_slash(
    runner: AntigravityRunner,
    command: str,
    *,
    flags: tuple[tuple[str, str], ...] = (),
    timeout_s: float = 15.0,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """Run ``agy -p <command> --output-format stream-json``; return its data.

    *command* is one slash word and *flags* are ``(flag, value)`` pairs;
    both go through ``utils/antigravity_argv.py`` (validated, emitted as
    ``--flag=value``), so no caller can hand agy a free-form argument.
    Never passes ``--conversation`` (account-level commands only). Raises
    ``AgySlashError`` (``invalid_argument`` / ``prespawn_blocked`` /
    ``timeout`` / ``spawn`` / ``unparseable``) or ``AntigravityNotSignedIn``.
    """
    try:
        command = antigravity_argv.check_slash_command(command)
        joined = [antigravity_argv.agy_flag(flag, value) for flag, value in flags]
    except antigravity_argv.AgyArgvError as exc:
        raise AgySlashError("invalid_argument", f"{exc.field}:{exc.reason}") from None
    blocked = runner._check_prespawn_ram_guard(None)
    if blocked is not None:
        raise AgySlashError("prespawn_blocked")
    tmp_dir: str | None = None
    if cwd is None:
        tmp_dir = tempfile.mkdtemp(prefix="untether-agy-")
    run_cwd = str(cwd) if cwd is not None else tmp_dir
    argv = [
        runner.command(),
        "-p",
        command,
        "--output-format",
        "stream-json",
        *joined,
    ]
    env = runner.env(state=None)
    if env is not None:
        env = {k: v for k, v in env.items() if not k.startswith(_GATE_ENV_PREFIX)}
    stdout = bytearray()
    stderr = bytearray()
    rc: int | None = None
    auth_required = [False]
    try:
        with anyio.fail_after(timeout_s):
            # Leaving manage_subprocess with agy still running terminates
            # its whole process group (#590), on the auth cancel and on
            # the timeout alike.
            async with manage_subprocess(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                cwd=run_cwd,
            ) as proc:
                with anyio.CancelScope() as auth_scope:
                    async with anyio.create_task_group() as tg:
                        tg.start_soon(_read_all, proc.stdout, stdout)
                        tg.start_soon(
                            _read_stderr, proc.stderr, stderr, auth_scope, auth_required
                        )
                    rc = await proc.wait()
    except TimeoutError as exc:
        raise AgySlashError("timeout") from exc
    except OSError as exc:
        raise AgySlashError("spawn", exc.__class__.__name__) from exc
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    if auth_required[0] or any(
        _stderr_line_is_auth(line)
        for line in stderr.decode("utf-8", errors="replace").splitlines()
    ):
        raise AntigravityNotSignedIn()
    data = _command_data(bytes(stdout))
    if data is None:
        failure = AgySlashError("unparseable", f"rc={rc}")
        failure.result_error = _result_error(bytes(stdout))
        failure.rc = rc
        failure.stderr_tail = (
            stderr[-_STDERR_TAIL_BYTES:].decode("utf-8", errors="replace") or None
        )
        raise failure
    return data


# ── `-p /config` sanity check (REVIEW-2 M5) ─────────────────────────────────


@dataclass(frozen=True, slots=True)
class AgyConfig:
    """The permission-relevant keys of agy's ``-p /config`` output."""

    tool_permission: str | None
    allow_non_workspace_access: bool
    allow_rules_count: int
    model_provider: str
    # 12 hex over the keys above (minus model_provider): one ⚠️ row per
    # (project, digest).
    digest: str


def parse_agy_config(data: dict[str, Any]) -> AgyConfig:
    tool_permission = data.get("toolPermission")
    permissions = data.get("permissions")
    allow = permissions.get("allow") if isinstance(permissions, dict) else None
    allow_rules = (
        [r for r in allow if isinstance(r, str)] if isinstance(allow, list) else []
    )
    non_workspace = data.get("allowNonWorkspaceAccess") is True
    provider = data.get("modelProvider")
    material = json.dumps(
        [tool_permission, non_workspace, sorted(allow_rules)], separators=(",", ":")
    )
    return AgyConfig(
        tool_permission=tool_permission if isinstance(tool_permission, str) else None,
        allow_non_workspace_access=non_workspace,
        allow_rules_count=len(allow_rules),
        model_provider=provider if isinstance(provider, str) else "",
        digest=hashlib.sha256(material.encode()).hexdigest()[:12],
    )


async def _run_agy_config(runner: AntigravityRunner) -> AgyConfig:
    data = await run_agy_slash(runner, "/config")
    config = data.get("config")
    if not isinstance(config, dict):
        raise AgySlashError("unparseable", "no config object")
    return parse_agy_config(config)


# Indirection so tests stub the probe (``tests/conftest.py``) without losing
# the real implementation.
_probe_agy_config = _run_agy_config


def agy_settings_path() -> Path:
    return Path.home() / ".gemini" / "antigravity-cli" / "settings.json"


_CONFIG_CACHE: dict[tuple[Any, ...], tuple[float, AgyConfig]] = {}
_CONFIG_FAILED: dict[tuple[Any, ...], float] = {}
_CONFIG_LOCKS: dict[str, anyio.Lock] = {}


def clear_config_cache() -> None:
    _CONFIG_CACHE.clear()
    _CONFIG_FAILED.clear()
    _CONFIG_LOCKS.clear()


def _cached(key: tuple[Any, ...]) -> tuple[bool, AgyConfig | None]:
    now = time.monotonic()
    hit = _CONFIG_CACHE.get(key)
    if hit is not None and now - hit[0] < CONFIG_TTL_S:
        return True, hit[1]
    failed_at = _CONFIG_FAILED.get(key)
    if failed_at is not None and now - failed_at < CONFIG_FAILURE_TTL_S:
        return True, None
    return False, None


def _config_cache_key(runner: AntigravityRunner) -> tuple[Any, ...]:
    from ..runners import antigravity as agy_runner

    cmd = runner.command()
    try:
        st = agy_settings_path().stat()
        settings_stat: tuple[int, int] | None = (st.st_size, st.st_mtime_ns)
    except OSError:
        settings_stat = None  # stat only (D33): never read the file
    return (cmd, agy_runner.cached_agy_version(cmd), settings_stat)


async def agy_config(runner: AntigravityRunner) -> AgyConfig | None:
    """agy's own permission settings, cached per (agy version, settings
    file stat) for an hour. ``None`` when the check failed. An attended
    Workspace run then goes on only as long as ``init.permission_mode``
    reports a safe value, and an unattended one is held (#1044)."""
    key = _config_cache_key(runner)
    hit, value = _cached(key)
    if hit:
        return value
    lock = _CONFIG_LOCKS.setdefault(runner.command(), anyio.Lock())
    async with lock:
        hit, value = _cached(key)
        if hit:
            return value
        try:
            config = await _probe_agy_config(runner)
        except AgySlashError as exc:
            logger.warning("antigravity.config_check.failed", kind=exc.kind)
            if exc.kind != "prespawn_blocked":  # transient: retry next run
                _CONFIG_FAILED[key] = time.monotonic()
            return None
        except Exception as exc:  # noqa: BLE001 — never block a run on this
            logger.warning(
                "antigravity.config_check.failed",
                kind="error",
                error_type=exc.__class__.__name__,
            )
            _CONFIG_FAILED[key] = time.monotonic()
            return None
        for stale in [k for k in _CONFIG_CACHE if k[0] == key[0]]:
            _CONFIG_CACHE.pop(stale, None)
        _CONFIG_FAILED.pop(key, None)
        _CONFIG_CACHE[key] = (time.monotonic(), config)
        logger.info(
            "antigravity.config_check.fetched",
            tool_permission=config.tool_permission,
            allow_rules=config.allow_rules_count,
            allow_non_workspace_access=config.allow_non_workspace_access,
            digest=config.digest,
        )
        return config


def auth_route(config: AgyConfig | None, environ: Any = None) -> str:
    """``api_key`` / ``adc`` / ``oauth`` (a failed check counts as OAuth,
    for the ToS notice only)."""
    env = os.environ if environ is None else environ
    if config is not None and config.model_provider == "gemini":
        return "api_key"
    if str(env.get("AGY_ADC_AUTH", "")).strip().lower() == "true":
        return "adc"
    return "oauth"


def peek_auth_route(environ: Any = None) -> str | None:
    """The auth route from the freshest unexpired ``-p /config`` answer a
    run already cached, or None when there is none (#979, ``/stats auth``).
    Never starts agy. It says which route agy is set to use, not whether the
    sign-in still works."""
    now = time.monotonic()
    fresh = [hit for hit in _CONFIG_CACHE.values() if now - hit[0] < CONFIG_TTL_S]
    if not fresh:
        return None
    return auth_route(max(fresh, key=lambda hit: hit[0])[1], environ)


# ── `/usage` quota (phase 04, D5) ───────────────────────────────────────────
# Parser and formatter ported from PR #766 (Manuel Naranjo), minus its
# cross-group "worst bucket" (audit R5: the groups are separate pools) and
# with every agy string escaped and capped.

QUOTA_TTL_S = 60.0
QUOTA_TIMEOUT_S = 15.0
MAX_GROUPS = 8
MAX_BUCKETS = 8
MAX_NAME_CHARS = 80
_MAX_RESET_CHARS = 40
_WINDOW_LABELS = {"5h": "5-hour", "weekly": "Weekly"}
_WINDOW_ORDER = {"5h": 0, "weekly": 1}
_BAR_WIDTH = 10


@dataclass(frozen=True, slots=True)
class QuotaBucket:
    id: str
    name: str
    window: str
    utilisation: float  # percent used, 0 to 100
    resets_at: str | None  # ISO 8601 (agy's piped output keeps UTC)


@dataclass(frozen=True, slots=True)
class QuotaGroup:
    name: str
    buckets: tuple[QuotaBucket, ...]


def _short_str(value: Any, limit: int = MAX_NAME_CHARS) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _parse_reset(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > _MAX_RESET_CHARS:
        return None
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return None
    return value


def _parse_bucket(raw: Any) -> QuotaBucket | None:
    if not isinstance(raw, dict):
        return None
    fraction = raw.get("remaining_fraction")
    if (
        isinstance(fraction, bool)
        or not isinstance(fraction, int | float)
        or not math.isfinite(fraction)
    ):
        return None
    return QuotaBucket(
        id=_short_str(raw.get("id")),
        name=_short_str(raw.get("name")),
        window=_short_str(raw.get("window"), 16),
        utilisation=max(0.0, min(100.0, (1.0 - float(fraction)) * 100.0)),
        resets_at=_parse_reset(raw.get("reset_time")),
    )


def parse_quota(data: Any) -> list[QuotaGroup]:
    """agy ``/usage`` ``command.data`` → quota groups, each with its own
    buckets (5-hour first). Malformed entries are skipped, never raised."""
    raw_groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(raw_groups, list):
        return []
    groups: list[QuotaGroup] = []
    for raw in raw_groups[:MAX_GROUPS]:
        if not isinstance(raw, dict):
            continue
        raw_buckets = raw.get("buckets")
        buckets = [
            b
            for b in (
                _parse_bucket(item)
                for item in (
                    raw_buckets[:MAX_BUCKETS] if isinstance(raw_buckets, list) else []
                )
            )
            if b is not None
        ]
        buckets.sort(key=lambda b: _WINDOW_ORDER.get(b.window, len(_WINDOW_ORDER)))
        groups.append(
            QuotaGroup(name=_short_str(raw.get("name")), buckets=tuple(buckets))
        )
    return groups


def _time_until(iso_ts: str, now: datetime | None = None) -> str:
    reset = datetime.fromisoformat(iso_ts)
    if reset.tzinfo is None:
        reset = reset.replace(tzinfo=UTC)
    current = now or datetime.now(UTC)
    total = max(0, int((reset - current).total_seconds()))
    hours, rem = divmod(total, 3600)
    if hours >= 24:
        return f"{hours // 24}d {hours % 24}h"
    if hours:
        return f"{hours}h {rem // 60}m"
    return f"{rem // 60}m"


def _bar(pct: float) -> str:
    filled = max(0, min(_BAR_WIDTH, round(pct / 100 * _BAR_WIDTH)))
    return "█" * filled + "░" * (_BAR_WIDTH - filled)


def format_quota_html(
    groups: list[QuotaGroup], *, now: datetime | None = None
) -> list[str]:
    """Telegram HTML lines, one block per group. Every agy-provided string
    is escaped; errors are rendered by the caller."""
    if not groups:
        return ["agy returned no quota groups."]
    lines: list[str] = []
    for group in groups:
        lines.append(f"<b>{html.escape(group.name or 'Quota')}</b>")
        if not group.buckets:
            lines.append("• no limits reported")
        for bucket in group.buckets:
            label = _WINDOW_LABELS.get(bucket.window) or html.escape(
                bucket.name or bucket.window or "Limit"
            )
            row = (
                f"• {label}: {_bar(bucket.utilisation)} {bucket.utilisation:.0f}% used"
            )
            # An untouched window hasn't started, so its reset time means
            # nothing (PR #766 behaviour).
            if bucket.resets_at and bucket.utilisation > 0:
                row += f" · resets in {_time_until(bucket.resets_at, now)}"
            lines.append(row)
    return lines


@dataclass(frozen=True, slots=True)
class QuotaSnapshot:
    groups: list[QuotaGroup]
    age_s: float


@dataclass(frozen=True, slots=True)
class QuotaCacheStats:
    last_success_wall: float | None
    age_s: float | None
    last_error_kind: str | None


def _redact(text: str) -> str:
    """URLs first (whole, query string included), then paths (R10)."""
    from ..runner import _URL_RE, _sanitise_stderr

    return _sanitise_stderr(_URL_RE.sub("[url]", text))


class _SlashCache[T]:
    """Private cache for one zero-token ``agy -p /<command>`` answer
    (``/usage``: 60 s, ``/credits``: 300 s). Each instance has its own
    lazily created lock — never Claude's ``usage_cache`` lock, so a slow agy
    can't hold up Claude's footer. Failures are not cached (a fresh sign-in
    shows at once)."""

    def __init__(
        self,
        *,
        command: str,
        parse: Callable[[Any], T],
        ttl_s: float,
        event: str,
        log_fields: Callable[[T], dict[str, Any]],
    ) -> None:
        self._command = command
        self._parse = parse
        self._ttl_s = ttl_s
        self._event = event
        self._log_fields = log_fields
        self.reset()

    def reset(self) -> None:
        self._lock: anyio.Lock | None = None
        self._value: tuple[str, float, T] | None = None
        self.last_success_wall: float | None = None
        self.last_error_kind: str | None = None

    def peek(self, cmd: str | None, max_age_s: float) -> tuple[T, float] | None:
        """``(value, age)`` when one no older than *max_age_s* is held for
        *cmd* (None: any agy). Never fetches."""
        if self._value is None or (cmd is not None and self._value[0] != cmd):
            return None
        age = time.monotonic() - self._value[1]
        if age >= max_age_s:
            return None
        return self._value[2], age

    def stats(self) -> QuotaCacheStats:
        age = time.monotonic() - self._value[1] if self._value is not None else None
        return QuotaCacheStats(
            last_success_wall=self.last_success_wall,
            age_s=age,
            last_error_kind=self.last_error_kind,
        )

    async def get_or_fetch(self, runner: AntigravityRunner) -> tuple[T, float]:
        cmd = runner.command()
        hit = self.peek(cmd, self._ttl_s)
        if hit is not None:
            return hit
        if self._lock is None:
            self._lock = anyio.Lock()
        async with self._lock:
            hit = self.peek(cmd, self._ttl_s)
            if hit is not None:
                return hit
            start = time.monotonic()
            try:
                data = await run_agy_slash(
                    runner, self._command, timeout_s=QUOTA_TIMEOUT_S
                )
            except AgySlashError as exc:
                self.last_error_kind = exc.kind
                logger.warning(
                    f"{self._event}.failed",
                    kind=exc.kind,
                    detail=_redact(str(exc)[:200]),
                )
                raise
            except Exception as exc:
                self.last_error_kind = exc.__class__.__name__
                logger.warning(
                    f"{self._event}.failed",
                    kind="error",
                    error_type=exc.__class__.__name__,
                )
                raise
            value = self._parse(data)
            now = time.monotonic()
            self._value = (cmd, now, value)
            self.last_success_wall = time.time()
            self.last_error_kind = None
            logger.info(
                f"{self._event}.fetched",
                duration_ms=int((now - start) * 1000),
                **self._log_fields(value),
            )
            return value, 0.0


_QUOTA_CACHE: _SlashCache[list[QuotaGroup]] = _SlashCache(
    command="/usage",
    parse=parse_quota,
    ttl_s=QUOTA_TTL_S,
    event="antigravity.quota",
    log_fields=lambda groups: {"groups": len(groups)},
)


async def get_quota(runner: AntigravityRunner) -> QuotaSnapshot:
    """agy's quota groups, from the 60 s cache or one ``-p /usage`` probe.
    Only ``/usage`` calls this. Raises ``AgySlashError`` /
    ``AntigravityNotSignedIn``."""
    groups, age_s = await _QUOTA_CACHE.get_or_fetch(runner)
    return QuotaSnapshot(groups=groups, age_s=age_s)


def peek_quota(cmd: str | None, *, max_age_s: float) -> QuotaSnapshot | None:
    """What ``/usage`` last cached for *cmd* (None: any agy), if no older
    than *max_age_s*. Never starts agy: the run footer reads this (#979,
    REVIEW M8)."""
    hit = _QUOTA_CACHE.peek(cmd, max_age_s)
    return None if hit is None else QuotaSnapshot(groups=hit[0], age_s=hit[1])


def quota_cache_stats() -> QuotaCacheStats:
    return _QUOTA_CACHE.stats()


def reset_quota_cache() -> None:
    _QUOTA_CACHE.reset()
    _CREDITS_CACHE.reset()


# ── run footer (#979): a line built from what `/usage` cached ───────────────

# The footer never fetches; a cached quota older than this is not shown.
FOOTER_MAX_AGE_S = 900.0
_FOOTER_WARN_PCT = 70  # Claude's footer thresholds (runner_bridge)
_FOOTER_CRITICAL_PCT = 90
_FOOTER_NAME_CHARS = 40
_FOOTER_WINDOW_LABELS = {"5h": "5h", "weekly": "wk"}


def _footer_text(value: str) -> str:
    """One short plain line of an agy-provided name. Backticks go too: the
    final's own resume line is the only code span a reply may be routed by."""
    return " ".join(value.replace("`", "").split())[:_FOOTER_NAME_CHARS]


def _footer_label(bucket: QuotaBucket) -> str:
    return _FOOTER_WINDOW_LABELS.get(bucket.window) or _footer_text(
        bucket.window or bucket.name or "limit"
    )


def format_quota_footer(
    snapshot: QuotaSnapshot, *, always_show: bool, now: datetime | None = None
) -> list[str]:
    """Plain-text footer lines for a final, one per quota group (the groups
    are separate pools, audit R5).

    *always_show*: a compact ``⚡ <group> 5h: N% | wk: N%`` line per group.
    Otherwise only groups with a limit at 70 % or more, with Claude's
    icons (⚡ / ⚠️ from 90 % / 🛑 at 100 %). A snapshot older than a minute
    says how old it is."""
    current = now or datetime.now(UTC)
    age = f" · {int(snapshot.age_s // 60)}m ago" if snapshot.age_s >= 60 else ""
    lines: list[str] = []
    for group in snapshot.groups:
        if not group.buckets:
            continue
        name = _footer_text(group.name) or "Quota"
        worst = max(group.buckets, key=lambda b: b.utilisation)
        if not always_show and worst.utilisation < _FOOTER_WARN_PCT:
            continue
        if not always_show and worst.utilisation >= 100:
            reset = (
                f" \u2014 resets in {_time_until(worst.resets_at, current)}"
                if worst.resets_at
                else ""
            )
            lines.append(
                f"\U0001f6d1 {name} {_footer_label(worst)} limit hit{reset}{age}"
            )
            continue
        icon = "\u26a1"
        if not always_show and worst.utilisation >= _FOOTER_CRITICAL_PCT:
            icon = "\u26a0\ufe0f"
        parts = [
            f"{_footer_label(b)}: {b.utilisation:.0f}%"
            + (
                f" ({_time_until(b.resets_at, current)})"
                if b.resets_at and b.utilisation >= 50
                else ""
            )
            for b in group.buckets
        ]
        lines.append(f"{icon} {name} {' | '.join(parts)}{age}")
    return lines


# ── AI credits (#979): `-p /credits`, 0 tokens ──────────────────────────────
# `command.data` is `{"remaining_credits": 2500, "upgrade_uri": "https://…"}`
# on agy 1.3.1 to 1.3.3 (probes/1.3.3/z-credits.jsonl).

CREDITS_TTL_S = 300.0
_UPGRADE_URI_RE = re.compile(r"https://antigravity\.google/[A-Za-z0-9._~/?=&%-]{0,200}")


@dataclass(frozen=True, slots=True)
class AgyCredits:
    remaining: int | None
    upgrade_uri: str | None  # only ever an https://antigravity.google/ link


def parse_credits(data: Any) -> AgyCredits:
    """agy ``/credits`` ``command.data`` → balance and upgrade link. A
    balance that is not a non-negative integer is None; a link that is not a
    plain ``https://antigravity.google/…`` URL is dropped."""
    raw = data if isinstance(data, dict) else {}
    remaining = raw.get("remaining_credits")
    if isinstance(remaining, bool) or not isinstance(remaining, int) or remaining < 0:
        remaining = None
    uri = raw.get("upgrade_uri")
    if not isinstance(uri, str) or _UPGRADE_URI_RE.fullmatch(uri) is None:
        uri = None
    return AgyCredits(remaining=remaining, upgrade_uri=uri)


def format_credits_html(credits: AgyCredits) -> str | None:
    """``AI credits: 2,500 remaining · get more`` (Telegram HTML), or None
    when agy gave no usable balance."""
    if credits.remaining is None:
        return None
    line = f"AI credits: {credits.remaining:,} remaining"
    if credits.upgrade_uri:
        line += f' · <a href="{html.escape(credits.upgrade_uri)}">get more</a>'
    return line


_CREDITS_CACHE: _SlashCache[AgyCredits] = _SlashCache(
    command="/credits",
    parse=parse_credits,
    ttl_s=CREDITS_TTL_S,
    event="antigravity.credits",
    log_fields=lambda credits: {"has_balance": credits.remaining is not None},
)


async def get_credits(runner: AntigravityRunner) -> AgyCredits:
    """agy's AI-credits balance, from the 300 s cache or one ``-p /credits``
    probe. Only ``/usage`` calls this. Raises ``AgySlashError`` /
    ``AntigravityNotSignedIn``."""
    return (await _CREDITS_CACHE.get_or_fetch(runner))[0]


# ── per-model effort levels (phase 05, D29) ─────────────────────────────────
# `-p /effort [--model <m>]` answers `{"adjustable": true, "current": …,
# "available": [...]}` for 0 tokens (probes/1.3.x/z-model-effort-combos.txt);
# a fixed-effort model (gpt-oss-120b) answers `{"adjustable": false}`.

EFFORT_TIMEOUT_S = 10.0
# An ``unparseable`` probe is asked once more after this pause: seen once
# just after an agy run in the same chat closed, fine when reopened (#1507).
EFFORT_RETRY_DELAY_S = 1.5
_LOG_EXCERPT_CHARS = 200
EFFORT_VOCABULARY: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
EFFORT_CACHE_MAX = 64
_DEFAULT_MODEL_KEY = "<default>"
_MODEL_LOG_CHARS = 80

# (agy command, its (realpath, mtime) or None, model or "<default>") → levels.
_EFFORT_CACHE: dict[tuple[Any, ...], tuple[str, ...]] = {}
_EFFORT_LOCK: anyio.Lock | None = None


def clear_effort_cache() -> None:
    global _EFFORT_LOCK
    _EFFORT_CACHE.clear()
    _EFFORT_LOCK = None


def _agy_binary_key(cmd: str) -> tuple[str, float] | None:
    """The version cache's key (08 §4): agy self-updates in place, so a new
    mtime drops every remembered list. A stat, never a spawn."""
    from ..runners import antigravity as agy_runner

    return agy_runner._cache_key(cmd)


def _effort_key(cmd: str, model: str | None) -> tuple[Any, ...]:
    return (cmd, _agy_binary_key(cmd), model or _DEFAULT_MODEL_KEY)


def parse_model_efforts(data: Any) -> tuple[str, ...] | None:
    """agy ``/effort`` ``command.data`` → the levels the model accepts, in
    our order. ``()`` for a fixed-effort model; None when unreadable."""
    if not isinstance(data, dict):
        return None
    available = data.get("available")
    if isinstance(available, list):
        names = {item for item in available[:32] if isinstance(item, str)}
        return tuple(level for level in EFFORT_VOCABULARY if level in names)
    if data.get("adjustable") is False:
        return ()
    return None


def peek_model_efforts(cmd: str, model: str | None) -> tuple[str, ...] | None:
    """The remembered list for *model* (None = agy's default model), or None
    when the Effort page hasn't asked yet. Never spawns."""
    return _EFFORT_CACHE.get(_effort_key(cmd, model))


def remember_model_efforts(
    cmd: str, model: str | None, levels: tuple[str, ...]
) -> None:
    key = _effort_key(cmd, model)
    if key not in _EFFORT_CACHE and len(_EFFORT_CACHE) >= EFFORT_CACHE_MAX:
        # Drop lists for an older binary first, then the oldest entry.
        stale = [k for k in _EFFORT_CACHE if k[:2] != key[:2]]
        for old in stale or [next(iter(_EFFORT_CACHE))]:
            _EFFORT_CACHE.pop(old, None)
    _EFFORT_CACHE[key] = levels


# agy 1.3.3 refuses ``/effort --model=<id>`` for a model that has no default
# level, before running the command, and names the levels in the refusal:
# ``--model gemini-3.1-pro requires --effort (available: low, high)``.
# agy 1.3.4 answers instead, at the model's default level (probed 2026-10-13);
# the refusal is still read for older agy.
_EFFORT_REFUSAL_RE = re.compile(r"requires --effort \(available: ([a-z, ]{1,64})\)")


def efforts_from_refusal(error: str | None) -> list[str] | None:
    """The level names in agy's "requires --effort" refusal, or None."""
    if not error:
        return None
    match = _EFFORT_REFUSAL_RE.search(error)
    if match is None:
        return None
    return [name.strip() for name in match.group(1).split(",") if name.strip()]


def _log_excerpt(text: str | None) -> str | None:
    """Redacted, then cut to its last ``_LOG_EXCERPT_CHARS`` characters."""
    if not text:
        return None
    return redact_agy_text(text).strip()[-_LOG_EXCERPT_CHARS:] or None


async def _run_model_efforts(
    runner: AntigravityRunner, model: str | None
) -> dict[str, Any]:
    try:
        return await run_agy_slash(
            runner,
            "/effort",
            flags=(("--model", model),) if model else (),
            timeout_s=EFFORT_TIMEOUT_S,
        )
    except AgySlashError as exc:
        available = efforts_from_refusal(exc.result_error)
        if available is None:
            raise
        # ``parse_model_efforts`` keeps only names from our own vocabulary.
        return {"available": available}


# Indirection so tests stub the probe (``tests/conftest.py``).
_probe_model_efforts = _run_model_efforts


async def agy_model_efforts(
    runner: AntigravityRunner, model: str | None
) -> tuple[str, ...] | None:
    """The effort levels *model* accepts, from the cache or one zero-token
    ``-p /effort`` probe (≤ 10 s). Cached for the process lifetime per agy
    binary and model; a failure returns None and is not cached. Only the
    ``/config`` Effort page and setting a level call this (D29, #1700: never
    per run)."""
    global _EFFORT_LOCK
    cmd = runner.command()
    hit = peek_model_efforts(cmd, model)
    if hit is not None:
        return hit
    if _EFFORT_LOCK is None:
        _EFFORT_LOCK = anyio.Lock()
    async with _EFFORT_LOCK:
        hit = peek_model_efforts(cmd, model)
        if hit is not None:
            return hit
        if model is not None:
            try:
                antigravity_argv.check_model(model)
            except antigravity_argv.AgyArgvError as exc:
                # Never spawned, never cached, never echoed.
                logger.warning(
                    "antigravity.effort.probe_failed",
                    model=antigravity_argv.safe_preview(model),
                    kind="invalid_model",
                    reason=exc.reason,
                )
                return None
        label = (model or _DEFAULT_MODEL_KEY)[:_MODEL_LOG_CHARS]
        levels: tuple[str, ...] | None = None
        kind = "unparseable"
        failure: AgySlashError | None = None
        for attempt in range(2):
            if attempt:
                await anyio.sleep(EFFORT_RETRY_DELAY_S)
            failure = None
            try:
                levels = parse_model_efforts(await _probe_model_efforts(runner, model))
            except AgySlashError as exc:
                kind, failure = exc.kind, exc
            except Exception as exc:  # noqa: BLE001 — a page render must not fail
                kind = exc.__class__.__name__
            if failure is None or failure.kind != "unparseable":
                break
        if levels is None:
            logger.warning(
                "antigravity.effort.probe_failed",
                model=label,
                kind=kind,
                rc=failure.rc if failure else None,
                result_error=_log_excerpt(failure.result_error if failure else None),
                stderr=_log_excerpt(failure.stderr_tail if failure else None),
            )
            return None
        remember_model_efforts(cmd, model, levels)
        logger.info("antigravity.effort.probe", model=label, available=list(levels))
        return levels


# ── print-mode commands (#1472) ─────────────────────────────────────────────
# `-p /help` lists agy's "Commands available in print mode" for 0 tokens:
# `{"commands": [{"name": "usage", "aliases": ["quota"], …}, …]}`. agy 1.5.25
# dropped `compact` from it, and a `/compact` it doesn't list reaches the
# model as a prompt, so the runner sends `/compact` only when it is listed.

HELP_TIMEOUT_S = 10.0
# (agy command, its (realpath, mtime) or None) → command names and aliases.
_HEADLESS_CACHE: dict[tuple[Any, ...], frozenset[str]] = {}


def clear_headless_cache() -> None:
    _HEADLESS_CACHE.clear()


def parse_headless_commands(data: Any) -> frozenset[str] | None:
    """agy ``/help`` ``command.data`` → its command names and aliases, or
    None when unreadable."""
    commands = data.get("commands") if isinstance(data, dict) else None
    if not isinstance(commands, list):
        return None
    names: set[str] = set()
    for item in commands[:256]:
        if not isinstance(item, dict):
            continue
        aliases = item.get("aliases")
        for name in [item.get("name"), *(aliases if isinstance(aliases, list) else [])]:
            if isinstance(name, str):
                names.add(name)
    return frozenset(names)


async def _run_headless_commands(runner: AntigravityRunner) -> dict[str, Any]:
    return await run_agy_slash(runner, "/help", timeout_s=HELP_TIMEOUT_S)


# Indirection so tests stub the probe (``tests/conftest.py``).
_probe_headless_commands = _run_headless_commands


async def agy_headless_commands(runner: AntigravityRunner) -> frozenset[str] | None:
    """The slash commands this agy answers in print mode, from the cache or
    one zero-token ``-p /help`` probe (≤ 10 s). Cached per agy binary (an
    update asks again); a failure returns None and is not cached."""
    cmd = runner.command()
    key = (cmd, _agy_binary_key(cmd))
    hit = _HEADLESS_CACHE.get(key)
    if hit is not None:
        return hit
    names: frozenset[str] | None = None
    kind = "unparseable"
    try:
        names = parse_headless_commands(await _probe_headless_commands(runner))
    except AgySlashError as exc:
        kind = exc.kind
    except Exception as exc:  # noqa: BLE001 — a /compact must not crash the run
        kind = exc.__class__.__name__
    if names is None:
        logger.warning("antigravity.help.probe_failed", kind=kind)
        return None
    _HEADLESS_CACHE[key] = names
    logger.info("antigravity.help.probe", commands=sorted(names)[:64])
    return names
