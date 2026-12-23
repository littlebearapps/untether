"""Pydantic models for trigger configuration."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic.types import StrictBool, StrictInt

from ..logging import get_logger
from .cron_expr import CronExpressionError, parse_cron_expression

logger = get_logger(__name__)

_SAFE_PATH_RE = re.compile(r"^/[a-zA-Z0-9/_.-]+$")

NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]

#: #1125: the shortest per-trigger ``max_elapsed_s``.
MIN_MAX_ELAPSED_S = 30
#: #1220: what a quiet trigger's answer starts with when it has nothing to say.
DEFAULT_QUIET_SENTINEL = "[quiet]"


# #1121: a trigger's `env` names and `agent` value.
_ENV_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]*")
_AGENT_RE = re.compile(r"[A-Za-z0-9._:/-]{1,128}")
# Shell / loader / runtime hooks: setting one can run code or redirect tools.
_RESERVED_ENV_EXACT = frozenset(
    {"ENV", "BASH_ENV", "IFS", "PS4", "SHELLOPTS", "PROMPT_COMMAND", "CLAUDECODE"}
)
_RESERVED_ENV_PREFIXES = ("LD_", "DYLD_", "PYTHON", "NODE_", "GIT_", "BASH_", "SSH_")


def reserved_trigger_env_name(name: str) -> bool:
    """#1121: names a trigger's ``env`` may not set — everything the engine
    env allowlist already passes (PATH, HOME, provider keys and tokens,
    ``CLAUDE_*``, ``UNTETHER_*``…), proxy/CA names, and loader/shell hooks."""
    from ..utils.env_policy import NETWORK_ENV_NAMES, is_allowed

    return (
        is_allowed(name)
        or name in NETWORK_ENV_NAMES
        or name in _RESERVED_ENV_EXACT
        or name.startswith(_RESERVED_ENV_PREFIXES)
    )


class TriggerServerSettings(BaseModel):
    """HTTP server settings for webhook reception."""

    # #1117: never echo raw input (secrets, auth headers) into errors.
    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True
    )

    host: str = "127.0.0.1"
    port: StrictInt = Field(default=9876, ge=1, le=65535)
    rate_limit: StrictInt = Field(default=60, ge=1)
    max_body_bytes: StrictInt = Field(default=1_048_576, ge=1024, le=10_485_760)
    # #1119: the server is reachable from outside this host even though it
    # binds loopback (a tunnel or reverse proxy in front). Turns the
    # ``auth = "none"`` refusal back on, whatever the bind address.
    exposed: StrictBool = False
    # #1119: header the proxy sets to the real client address (e.g.
    # ``CF-Connecting-IP``). Honoured only when ``exposed`` is on and the TCP
    # peer is loopback, for the failed-auth lockout bucket and for logs.
    trusted_proxy_header: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9-]{1,64}$"
    )


class TriggerRunOptions(BaseModel):
    """Per-trigger run options shared by crons and webhooks (#1122).

    One definition, so every option, its validator and its default exist
    once and a webhook forwards exactly what a cron does.
    """

    # #1117: never echo raw input (secrets, auth headers) into errors.
    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True
    )

    engine: NonEmptyStr | None = None
    permission_mode: NonEmptyStr | None = None
    # #743: this trigger's own model / effort (reasoning) for its run only;
    # unset inherits the chat's /model and reasoning, then engine config.
    model: NonEmptyStr | None = None
    reasoning: NonEmptyStr | None = None
    # #1118: Claude's pre-approved tools for this trigger's runs only. Replaces
    # `[engines.claude] allowed_tools`; `[]` pre-approves nothing.
    allowed_tools: list[str] | None = None
    # #1121: literal env vars added to this trigger's runs (never templated,
    # never logged), and a named Claude Code agent (`--agent=<name>`).
    env: dict[str, str] | None = None
    agent: NonEmptyStr | None = None
    # #1125: run budgets. Claude's native `--max-turns` / `--max-budget-usd`
    # (both per query, probe 8) plus a run-wide check across live-session
    # wake turns; `max_elapsed_s` is Untether's wall-clock limit (agy's own
    # `--print-timeout`), every engine.
    max_turns: StrictInt | None = Field(default=None, ge=1)
    max_budget_usd: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    max_elapsed_s: StrictInt | None = Field(default=None, ge=MIN_MAX_ELAPSED_S)
    # #1220: a run whose answer opens with `quiet_sentinel` (default
    # `DEFAULT_QUIET_SENTINEL`) ends with no message (its progress and label
    # are deleted); failures always post. None = unset, so existing entries
    # dump unchanged.
    quiet_unless_output: StrictBool | None = None
    quiet_sentinel: (
        Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)
        ]
        | None
    ) = None

    @field_validator("quiet_sentinel")
    @classmethod
    def _validate_quiet_sentinel(cls, v: str | None) -> str | None:
        if v is not None and not v.isprintable():
            raise ValueError("quiet_sentinel must be one line of printable text")
        return v

    @model_validator(mode="after")
    def _validate_quiet(self) -> Self:
        # A sentinel with quiet off would be ignored silently.
        if self.quiet_sentinel is not None and not self.quiet_unless_output:
            raise ValueError("quiet_sentinel needs quiet_unless_output = true")
        return self

    def effective_quiet_sentinel(self) -> str | None:
        """#1220: the sentinel when quiet end is on, else None."""
        if not self.quiet_unless_output:
            return None
        return self.quiet_sentinel or DEFAULT_QUIET_SENTINEL

    @field_validator("max_budget_usd", mode="before")
    @classmethod
    def _reject_bool_budget(cls, v: Any) -> Any:
        if isinstance(v, bool):
            raise ValueError("max_budget_usd must be a number of US dollars")
        return v

    @field_validator("env")
    @classmethod
    def _validate_env(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        # Errors name the variable, never its value.
        for name, value in (v or {}).items():
            if not _ENV_NAME_RE.fullmatch(name):
                raise ValueError(
                    f"invalid env name {name!r}: use A-Z, 0-9 and _ "
                    "(not starting with a digit)"
                )
            if reserved_trigger_env_name(name):
                raise ValueError(
                    f"env {name} is reserved: a trigger can't set the "
                    "service's own or engine-managed variables"
                )
            if "{{" in value or "\x00" in value:
                raise ValueError(
                    f"env {name}: values are literal text; "
                    "'{{' and NUL characters aren't allowed"
                )
        return v

    @field_validator("agent")
    @classmethod
    def _validate_agent(cls, v: str | None) -> str | None:
        # Plugin agents look like `plugin:name`; joined as `--agent=<v>`.
        if v is not None and (v.startswith("-") or not _AGENT_RE.fullmatch(v)):
            raise ValueError(
                f"invalid agent {v!r}: use letters, digits and . _ : / - "
                "(not starting with '-')"
            )
        return v

    @field_validator("model")
    @classmethod
    def _validate_model(cls, v: str | None) -> str | None:
        # Free-form like /model set (the engine rejects unknown names), but
        # never something that could read as another argv flag or carry
        # whitespace / control characters into argv and logs.
        if v is None:
            return v
        if v.startswith("-") or any(ch.isspace() or not ch.isprintable() for ch in v):
            raise ValueError(
                f"invalid model {v!r}: must not start with '-' or contain "
                "whitespace or control characters"
            )
        return v

    @field_validator("allowed_tools")
    @classmethod
    def _validate_allowed_tools(cls, v: list[str] | None) -> list[str] | None:
        # Joined with ',' into the one argv value after --allowedTools.
        if v is None:
            return v
        tools = [tool.strip() for tool in v]
        for tool in tools:
            if (
                not tool
                or tool.startswith("-")
                or "," in tool
                or not tool.isprintable()
            ):
                raise ValueError(
                    f"invalid allowed_tools entry {tool!r}: must be non-empty, "
                    "not start with '-', and contain no ',' or control characters"
                )
        return tools

    @model_validator(mode="after")
    def _validate_permission_mode(self) -> Self:
        # Import lazily to avoid circular import at module load.
        from ..runners.run_options import VALID_PERMISSION_MODES_BY_ENGINE

        if self.permission_mode is None:
            return self
        allowed = VALID_PERMISSION_MODES_BY_ENGINE.get(self.engine or "")
        if allowed is None:
            # Engine absent from the dict (pi/opencode/amp, or engine unset) —
            # accept any non-empty string; the runner will silently no-op if
            # it doesn't recognise the value. Forward-compatible for engines
            # whose permission wiring is still pending (#331, #332).
            return self
        if self.permission_mode not in allowed:
            raise ValueError(
                f"unknown permission_mode {self.permission_mode!r} for engine "
                f"{self.engine!r}; allowed values: {sorted(allowed)}"
            )
        return self

    @model_validator(mode="after")
    def _validate_reasoning(self) -> Self:
        """#743: strict when ``engine`` is explicit, else the global table.

        With no ``engine`` the trigger resolves later (project default, #862);
        a level that engine doesn't allow gets the executor's run-time note.
        """
        if self.reasoning is None:
            return self
        # Import lazily to avoid a circular import at module load.
        from ..telegram.engine_overrides import (
            REASONING_LEVELS,
            allowed_reasoning_levels,
            reasoning_level_allowed,
            supports_reasoning,
        )

        level = self.reasoning.lower()
        if self.engine is not None:
            if not supports_reasoning(self.engine):
                raise ValueError(
                    f"reasoning is not supported for engine {self.engine!r}"
                )
            allowed = allowed_reasoning_levels(self.engine)
            ok = reasoning_level_allowed(self.engine, level)  # #1519: OpenCode
        else:
            allowed = REASONING_LEVELS
            ok = level in allowed
        if not ok:
            where = f"engine {self.engine!r}" if self.engine else "any engine"
            raise ValueError(
                f"unknown reasoning {self.reasoning!r} for {where}; "
                f"allowed values: {list(allowed)}"
            )
        self.reasoning = level
        return self

    @model_validator(mode="after")
    def _validate_claude_only_keys(self) -> Self:
        # #1118 (D4): an engine-specific key needs an explicit engine, so it
        # is never dropped silently when the project's default engine turns
        # out to be another one.
        if self.allowed_tools is not None and self.engine != "claude":
            raise ValueError('allowed_tools needs engine = "claude"')
        if self.agent is not None and self.engine != "claude":
            raise ValueError('agent needs engine = "claude"')  # #1121
        # #1125: only Claude has a native turn or cost cap.
        for name in ("max_turns", "max_budget_usd"):
            if getattr(self, name) is not None and self.engine != "claude":
                raise ValueError(f'{name} needs engine = "claude"')
        return self


# #1568: "21:00-07:00", zero-padded so the times compare as text.
_QUIET_HOURS_RE = re.compile(
    r"((?:[01][0-9]|2[0-3]):[0-5][0-9])-((?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


class TriggerLimits(TriggerRunOptions):
    """When and how often a cron or webhook may start a run (#1568).

    Checked before dispatch by ``caps.gate``; never part of the run itself.
    """

    # Zone of the schedule (crons), the cap's midnight and the quiet hours;
    # unset falls back to ``[triggers] default_timezone``, then host local.
    timezone: NonEmptyStr | None = None
    max_runs_per_day: StrictInt | None = Field(default=None, ge=1)
    quiet_hours: NonEmptyStr | None = None
    # None = "skip". Kept unset so a mode without a window can be refused.
    quiet_hours_mode: Literal["skip", "defer"] | None = None

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, v: str | None) -> str | None:
        if v is not None:
            try:
                ZoneInfo(v)
            except (ZoneInfoNotFoundError, KeyError):
                raise ValueError(
                    f"unknown timezone {v!r}; use IANA names like 'Australia/Melbourne'"
                ) from None
        return v

    @field_validator("quiet_hours")
    @classmethod
    def _validate_quiet_hours(cls, v: str | None) -> str | None:
        if v is None:
            return v
        match = _QUIET_HOURS_RE.fullmatch(v)
        if match is None:
            raise ValueError(
                f"invalid quiet_hours {v!r}: use 24-hour HH:MM-HH:MM, "
                "e.g. '21:00-07:00'"
            )
        if match[1] == match[2]:
            raise ValueError(f"invalid quiet_hours {v!r}: start and end are the same")
        return v

    @model_validator(mode="after")
    def _validate_quiet_hours_mode(self) -> Self:
        if self.quiet_hours_mode is not None and self.quiet_hours is None:
            raise ValueError("quiet_hours_mode needs quiet_hours")
        return self


# #1118: modes a webhook runs in only with `allow_unsafe_permission_mode =
# true` (they skip every approval, and a webhook's prompt is built from its
# request payload). Codex `auto` (Full auto) uses the user's own sandbox
# setting; its app-server tiers (#421) run `never` unattended and at most
# `workspace-write`, like Antigravity's Workspace, so they aren't listed.
UNSAFE_WEBHOOK_PERMISSION_MODES: dict[str, frozenset[str]] = {
    "claude": frozenset({"bypassPermissions"}),
    "antigravity": frozenset({"full"}),
    "codex": frozenset({"auto"}),
}
# #1597: engines with a safe mode Untether applies to an unattended webhook
# run (strict: Claude `default` with prompts denied, Codex `safe` read-only
# sandbox on exec and app-server, Antigravity Workspace; the keys of
# `telegram.loop.STRICT_WEBHOOK_DEFAULT_MODES`). Every other engine id (Pi,
# OpenCode, deprecated Gemini / AMP, plugins, ones added later) runs a
# payload-built prompt unchecked, so it needs the unsafe opt-in under strict
# defaults, given with an explicit engine and no permission_mode.
SAFE_MODE_WEBHOOK_ENGINES: frozenset[str] = frozenset(
    {"claude", "codex", "antigravity"}
)


def _no_safe_mode(engine: str | None) -> bool:
    return engine is not None and engine not in SAFE_MODE_WEBHOOK_ENGINES


class WebhookConfig(TriggerLimits):
    """Configuration for a single webhook endpoint."""

    # #1117: never echo raw input (secrets, auth headers) into errors.
    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True
    )

    id: NonEmptyStr
    path: NonEmptyStr
    project: NonEmptyStr | None = None

    @field_validator("path")
    @classmethod
    def _validate_path(cls, v: str) -> str:
        if not v.startswith("/"):
            raise ValueError("webhook path must start with '/'")
        if v == "/health":
            raise ValueError("webhook path must not be '/health' (reserved)")
        if not _SAFE_PATH_RE.match(v):
            raise ValueError(
                "webhook path must contain only alphanumeric characters, "
                "slashes, underscores, dots, and hyphens"
            )
        return v

    chat_id: StrictInt | None = None
    auth: Literal["bearer", "hmac-sha256", "hmac-sha1", "none"] = "bearer"
    # #1117: SecretStr so the value never reaches a repr, a log line or a
    # validation error; read it with ``get_secret_value()`` at the auth check.
    secret: SecretStr | None = Field(default=None, min_length=1)
    # #1219: read the secret from an environment variable or an owner-only
    # file instead (one of the three); resolved into ``secret`` at parse.
    secret_env: NonEmptyStr | None = Field(
        default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$"
    )
    secret_file: NonEmptyStr | None = None
    prompt_template: NonEmptyStr | None = None
    event_filter: NonEmptyStr | None = None

    @model_validator(mode="before")
    @classmethod
    def _resolve_secret_source(cls, data: Any) -> Any:
        """#1219: ``secret_env`` / ``secret_file`` → ``secret``. Errors name
        the variable or path and the fix, never the value."""
        if not isinstance(data, dict):
            return data
        sources = [k for k in ("secret", "secret_env", "secret_file") if data.get(k)]
        if len(sources) > 1:
            raise ValueError(f"set only one of {', '.join(sources)}")
        if sources == ["secret_env"]:
            name = str(data["secret_env"]).strip()
            value = os.environ.get(name, "").strip()
            if not value:
                raise ValueError(
                    f"secret_env: environment variable {name} is not set or empty "
                    "in Untether's environment"
                )
            return {**data, "secret": value}
        if sources == ["secret_file"]:
            return {**data, "secret": _read_secret_file(str(data["secret_file"]))}
        return data

    # --- Multipart file upload fields ---
    accept_multipart: bool = False
    file_destination: NonEmptyStr | None = None
    max_file_size_bytes: StrictInt = Field(default=52_428_800, ge=1024, le=104_857_600)

    # --- Non-agent action fields ---
    action: Literal["agent_run", "file_write", "http_forward", "notify_only"] = (
        "agent_run"
    )
    file_path: NonEmptyStr | None = None
    on_conflict: Literal["overwrite", "append_timestamp", "error"] = "overwrite"
    forward_url: NonEmptyStr | None = None
    forward_headers: dict[str, str] | None = None
    forward_method: Literal["POST", "PUT", "PATCH"] = "POST"
    message_template: NonEmptyStr | None = None
    notify_on_success: bool = False
    notify_on_failure: bool = False
    # #1118: lets this webhook's own permission_mode skip approvals (Claude
    # bypassPermissions, Antigravity full, Codex auto).
    allow_unsafe_permission_mode: StrictBool = False

    @model_validator(mode="after")
    def _validate_webhook_run_options(self) -> WebhookConfig:
        """#1118/#1122: run options apply to ``agent_run`` only; a webhook's
        own mode needs an explicit engine, an unsafe one an explicit opt-in."""
        set_options = [
            name
            for name in (
                "permission_mode",
                "model",
                "reasoning",
                "allowed_tools",
                "agent",
                "max_turns",  # #1125
                "max_budget_usd",
                "max_elapsed_s",
                "timezone",  # #1568
                "max_runs_per_day",
                "quiet_hours",
            )
            if getattr(self, name) is not None
        ]
        if self.env:
            set_options.append("env")  # #1121
        if self.quiet_unless_output:
            set_options.append("quiet_unless_output")  # #1220
        if self.allow_unsafe_permission_mode:
            set_options.append("allow_unsafe_permission_mode")
        if self.action != "agent_run":
            if set_options:
                raise ValueError(
                    f"{', '.join(set_options)} only applies when action='agent_run'"
                )
            return self
        if self.quiet_hours_mode == "defer":
            # #1568: a held webhook run would mean keeping its payload prompt.
            raise ValueError(
                'quiet_hours_mode = "defer" is for crons only; a webhook in '
                "quiet hours is always skipped"
            )
        mode = self.permission_mode
        if mode is not None:
            if self.engine is None:
                raise ValueError(
                    "permission_mode on a webhook needs an explicit engine"
                )
            from ..runners.run_options import VALID_PERMISSION_MODES_BY_ENGINE

            allowed = VALID_PERMISSION_MODES_BY_ENGINE.get(self.engine)
            if allowed is None:
                raise ValueError(
                    f"engine {self.engine!r} has no permission_mode a webhook can set"
                )
            if mode not in allowed:
                raise ValueError(
                    f"unknown permission_mode {mode!r} for engine "
                    f"{self.engine!r}; allowed values: {sorted(allowed)}"
                )
        unsafe = mode is not None and mode in UNSAFE_WEBHOOK_PERMISSION_MODES.get(
            self.engine or "", frozenset()
        )
        if unsafe and not self.allow_unsafe_permission_mode:
            raise ValueError(
                f"permission_mode {mode!r} skips every approval for a prompt built "
                "from the request payload; set allow_unsafe_permission_mode = true "
                "to allow it"
            )
        no_approval = mode is None and _no_safe_mode(self.engine)
        if self.allow_unsafe_permission_mode and not (unsafe or no_approval):
            raise ValueError(
                "allow_unsafe_permission_mode needs an explicit engine and an "
                "unsafe permission_mode (Claude bypassPermissions, Antigravity "
                "full, Codex auto), or an engine with no safe mode (such as pi "
                "or opencode)"
            )
        return self

    @model_validator(mode="after")
    def _require_secret_for_auth(self) -> WebhookConfig:
        if self.auth != "none" and not self.secret:
            raise ValueError(f"secret is required when auth={self.auth!r}")
        return self

    @model_validator(mode="after")
    def _validate_action_fields(self) -> WebhookConfig:
        if self.action == "agent_run" and not self.prompt_template:
            raise ValueError("prompt_template is required when action='agent_run'")
        if self.action == "file_write" and not self.file_path:
            raise ValueError("file_path is required when action='file_write'")
        if self.action == "http_forward" and not self.forward_url:
            raise ValueError("forward_url is required when action='http_forward'")
        if self.action == "notify_only" and not self.message_template:
            raise ValueError("message_template is required when action='notify_only'")
        return self


def withhold_trigger_secret_envs(raw_triggers: object) -> None:
    """#1601: withhold every ``secret_env`` name in a raw ``[triggers]``
    block from engines: valid or skipped entries, enabled or not. Called
    wherever the block is read (start-up and every reload)."""
    from ..utils.env_policy import withhold_secret_env

    hooks = raw_triggers.get("webhooks") if isinstance(raw_triggers, dict) else None
    if not isinstance(hooks, list):
        return
    withhold_secret_env(
        name.strip()
        for hook in hooks
        if isinstance(hook, dict)
        and isinstance(name := hook.get("secret_env"), str)
        and name.strip()
    )


def _read_secret_file(raw_path: str) -> str:
    """#1219: a webhook secret from an owner-only regular file (stripped)."""
    path = Path(raw_path.strip()).expanduser()
    if not path.is_absolute():
        raise ValueError(f"secret_file must be an absolute path: {path}")
    try:
        info = path.stat()
    except OSError as exc:
        raise ValueError(f"secret_file {path} can't be read: {exc.strerror}") from None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"secret_file {path} is not a regular file")
    if info.st_uid != os.getuid():
        raise ValueError(
            f"secret_file {path} must be owned by the user Untether runs as"
        )
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError(
            f"secret_file {path} is readable by other users; run `chmod 600 {path}`"
        )
    try:
        value = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        raise ValueError(f"secret_file {path} can't be read as text") from None
    if not value:
        raise ValueError(f"secret_file {path} is empty")
    return value


class CronFetchConfig(BaseModel):
    """Configuration for a cron pre-fetch step."""

    # #1117: never echo raw input (secrets, auth headers) into errors.
    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True
    )

    type: Literal["http_get", "http_post", "file_read"]
    url: NonEmptyStr | None = None
    headers: dict[str, str] | None = None
    body: NonEmptyStr | None = None
    file_path: NonEmptyStr | None = None
    timeout_seconds: StrictInt = Field(default=15, ge=1, le=60)
    parse_as: Literal["json", "text", "lines"] = "text"
    store_as: NonEmptyStr = "fetch_result"
    on_failure: Literal["abort", "run_with_error"] = "abort"
    max_bytes: StrictInt = Field(default=10_485_760, ge=1024, le=104_857_600)
    # #1220: an empty result (blank text, `[]`, `{}`, an HTTP 204) skips the
    # run: nothing is posted, the journal records `skipped_empty`.
    skip_if_empty: StrictBool = False

    @model_validator(mode="after")
    def _validate_fetch_fields(self) -> CronFetchConfig:
        if self.type in ("http_get", "http_post") and not self.url:
            raise ValueError(f"url is required when fetch type={self.type!r}")
        if self.type == "file_read" and not self.file_path:
            raise ValueError("file_path is required when fetch type='file_read'")
        return self


class CronConfig(TriggerLimits):
    """Configuration for a scheduled cron trigger."""

    # #1117: never echo raw input (secrets, auth headers) into errors.
    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True
    )

    id: NonEmptyStr
    schedule: NonEmptyStr
    project: NonEmptyStr | None = None
    chat_id: StrictInt | None = None
    prompt: NonEmptyStr | None = None
    prompt_template: NonEmptyStr | None = None
    fetch: CronFetchConfig | None = None
    run_once: bool = False

    @field_validator("schedule")
    @classmethod
    def _validate_schedule(cls, v: str) -> str:
        # #1144: the matcher's own grammar, so a schedule that loads is one
        # that can fire; a bad one is skipped and reported per entry (#1117).
        try:
            parse_cron_expression(v)
        except CronExpressionError as exc:
            raise ValueError(f"invalid cron schedule {v!r}: {exc}") from None
        return v

    @model_validator(mode="after")
    def _validate_prompt(self) -> CronConfig:
        if not self.prompt and not self.prompt_template:
            raise ValueError("either prompt or prompt_template is required")
        return self


class TriggersSettings(BaseModel):
    """Top-level trigger system configuration."""

    # #1117: never echo raw input (secrets, auth headers) into errors.
    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True
    )

    enabled: bool = False
    default_timezone: NonEmptyStr | None = None
    server: TriggerServerSettings = Field(default_factory=TriggerServerSettings)
    # #382: webhooks with auth="none" on a non-loopback bind are an
    # unauthenticated remote-agent-run (RCE) primitive. The server refuses to
    # bind such routes unless the operator explicitly opts in here (local demos).
    allow_unauthenticated_webhooks: bool = False
    # #1118 (D1 option B): "strict" gives agent_run webhooks safe defaults
    # (see `strict_webhook_problem` and `_apply_trigger_overrides`); "compat"
    # keeps 0.36.1 behaviour and warns. The default flips in 0.37.0.
    webhook_defaults: Literal["compat", "strict"] = "compat"

    @field_validator("default_timezone")
    @classmethod
    def _validate_default_timezone(cls, v: str | None) -> str | None:
        if v is not None:
            try:
                ZoneInfo(v)
            except (ZoneInfoNotFoundError, KeyError):
                raise ValueError(
                    f"unknown timezone {v!r}; use IANA names like 'Australia/Melbourne'"
                ) from None
        return v

    webhooks: list[WebhookConfig] = Field(default_factory=list)
    crons: list[CronConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_ids(self) -> TriggersSettings:
        webhook_ids = [w.id for w in self.webhooks]
        if len(webhook_ids) != len(set(webhook_ids)):
            raise ValueError("webhook ids must be unique")
        webhook_paths = [w.path for w in self.webhooks]
        if len(webhook_paths) != len(set(webhook_paths)):
            raise ValueError("webhook paths must be unique")
        cron_ids = [c.id for c in self.crons]
        if len(cron_ids) != len(set(cron_ids)):
            raise ValueError("cron ids must be unique")
        return self


#: #1117: bearer / HMAC secrets shorter than this get a warning; with
#: ``[triggers] webhook_defaults = "strict"`` the webhook is skipped (#1118).
MIN_WEBHOOK_SECRET_LENGTH = 32

#: #1118: the release where ``webhook_defaults = "strict"`` becomes the default.
STRICT_WEBHOOK_DEFAULTS_RELEASE = "0.37.0"


def _short_secret(webhook: WebhookConfig) -> bool:
    return (
        webhook.auth != "none"
        and webhook.secret is not None
        and len(webhook.secret.get_secret_value()) < MIN_WEBHOOK_SECRET_LENGTH
    )


def strict_webhook_problem(webhook: WebhookConfig) -> str | None:
    """Why strict ``webhook_defaults`` skips *webhook*, or ``None`` (#1118)."""
    if webhook.action == "agent_run" and webhook.project is None:
        return (
            "project is required for an agent_run webhook "
            '([triggers] webhook_defaults = "strict")'
        )
    if (
        webhook.action == "agent_run"
        and _no_safe_mode(webhook.engine)
        and not webhook.allow_unsafe_permission_mode
    ):
        return (
            f"engine {webhook.engine!r} has no safe mode for webhooks, so a webhook on it "
            "needs allow_unsafe_permission_mode = true "
            '([triggers] webhook_defaults = "strict")'
        )
    if _short_secret(webhook):
        return (
            f"secret must be at least {MIN_WEBHOOK_SECRET_LENGTH} characters "
            '([triggers] webhook_defaults = "strict"); use e.g. '
            "`openssl rand -hex 32`"
        )
    return None


def strict_webhook_changes(webhook: WebhookConfig) -> tuple[str, ...]:
    """What ``webhook_defaults = "strict"`` would change for *webhook* (#1118).

    Static (no chat or engine lookup), so it may list a change that makes no
    difference at run time, e.g. a missing ``allowed_tools`` in a chat whose
    mode already prompts. Order is stable for dedupe.
    """
    changes: list[str] = []
    if webhook.action == "agent_run":
        if webhook.project is None:
            changes.append("skipped: no project")
        # Pi and OpenCode have no mode to change (and can't set one).
        if webhook.permission_mode is None and webhook.engine in (
            None,
            "claude",
            "codex",
            "antigravity",
        ):
            changes.append(
                "runs in the engine's safe mode (Claude default, Codex safe, "
                "Antigravity Workspace) instead of the chat's"
            )
        if webhook.allowed_tools is None and webhook.engine in (None, "claude"):
            changes.append("no tools pre-approved for Claude")
        if _no_safe_mode(webhook.engine) and not webhook.allow_unsafe_permission_mode:
            # #1597
            changes.append(
                f"skipped: {webhook.engine} has no safe mode for webhooks "
                "(set allow_unsafe_permission_mode = true)"
            )
    if _short_secret(webhook):
        changes.append(f"skipped: secret under {MIN_WEBHOOK_SECRET_LENGTH} characters")
    return tuple(changes)


class StrictWebhookChange(NamedTuple):
    """A webhook that ``webhook_defaults = "strict"`` would change (#1118)."""

    webhook_id: str
    changes: tuple[str, ...]


def warn_strict_webhook_changes(
    settings: TriggersSettings, *, warned: set[StrictWebhookChange]
) -> list[StrictWebhookChange]:
    """#1118 compat mode: log ``trigger.webhook.strict_defaults_change`` once
    per webhook and change set; returns the newly logged ones. Nothing in
    strict mode."""
    if settings.webhook_defaults == "strict":
        return []
    new: list[StrictWebhookChange] = []
    for webhook in settings.webhooks:
        changes = strict_webhook_changes(webhook)
        if not changes:
            continue
        item = StrictWebhookChange(webhook.id, changes)
        if item in warned:
            continue
        warned.add(item)
        new.append(item)
        logger.warning(
            "trigger.webhook.strict_defaults_change",
            webhook_id=webhook.id,
            changes=list(changes),
            changes_in=STRICT_WEBHOOK_DEFAULTS_RELEASE,
            hint=(
                'Set [triggers] webhook_defaults = "strict" now, and give the '
                "webhook its own project, permission_mode and allowed_tools."
            ),
        )
    return new


class InvalidTrigger(NamedTuple):
    """One ``[[triggers.crons]]`` / ``[[triggers.webhooks]]`` entry that
    failed validation and was skipped (#1117)."""

    kind: Literal["cron", "webhook"]
    trigger_id: str
    error: str


class ParsedTriggerConfig(NamedTuple):
    """The valid trigger settings plus the entries that were skipped."""

    settings: TriggersSettings
    invalid: tuple[InvalidTrigger, ...]
    # #1279: every cron id written in the TOML, valid or skipped, so a
    # skipped run_once entry keeps its fired state.
    cron_ids: frozenset[str] = frozenset()
    # #1568: the same for webhooks, so a skipped entry keeps its day's count.
    webhook_ids: frozenset[str] = frozenset()


def format_trigger_error(exc: BaseException) -> str:
    """A one-line, secret-free summary of a trigger config error (#1117).

    Built from pydantic's structured errors without their ``input`` (the
    raw TOML values, which can hold a webhook secret or an auth header), so
    it is safe for logs, the issue-watcher and Telegram.
    """
    if isinstance(exc, ValidationError):
        parts = []
        for err in exc.errors(include_url=False, include_input=False):
            loc = ".".join(str(part) for part in err.get("loc", ()))
            msg = err.get("msg", "invalid value")
            parts.append(f"{loc}: {msg}" if loc else msg)
        return "; ".join(parts) or "invalid trigger config"
    return str(exc)


def _entry_label(kind: str, index: int, entry: object) -> str:
    raw_id = entry.get("id") if isinstance(entry, dict) else None
    if isinstance(raw_id, str) and raw_id.strip():
        return raw_id.strip()[:64]
    return f"{kind}s[{index}]"


def parse_trigger_config_isolated(raw: dict[str, Any]) -> ParsedTriggerConfig:
    """Parse trigger config, isolating each cron / webhook entry (#1117).

    Each ``[[triggers.crons]]`` / ``[[triggers.webhooks]]`` entry is
    validated on its own: a bad entry is skipped and reported in
    ``invalid``, the rest still load. Block-level problems still raise
    (``[triggers.server]``, unknown ``[triggers]`` keys, duplicate ids or
    paths across the valid entries), as one bad value there affects every
    trigger.
    """
    data = dict(raw)
    # A bad value fails the block below; only the exact "strict" applies here.
    strict = data.get("webhook_defaults") == "strict"
    invalid: list[InvalidTrigger] = []
    models: tuple[tuple[Literal["cron", "webhook"], str, type[BaseModel]], ...] = (
        ("cron", "crons", CronConfig),
        ("webhook", "webhooks", WebhookConfig),
    )
    for kind, key, model in models:
        entries = data.get(key)
        if not isinstance(entries, list):
            continue  # wrong type → the block-level parse reports it
        valid: list[BaseModel] = []
        for index, entry in enumerate(entries):
            try:
                parsed = model.model_validate(entry)
            except ValidationError as exc:
                invalid.append(
                    InvalidTrigger(
                        kind,
                        _entry_label(kind, index, entry),
                        format_trigger_error(exc),
                    )
                )
                continue
            # #1118: strict webhook rules skip only that entry too.
            problem = (
                strict_webhook_problem(parsed)
                if strict and isinstance(parsed, WebhookConfig)
                else None
            )
            if problem is not None:
                invalid.append(InvalidTrigger(kind, parsed.id, problem))
                continue
            valid.append(parsed)
        data[key] = valid
    return ParsedTriggerConfig(
        TriggersSettings.model_validate(data),
        tuple(invalid),
        _written_ids(raw.get("crons")),
        _written_ids(raw.get("webhooks")),
    )


def _written_ids(entries: object) -> frozenset[str]:
    return frozenset(
        entry["id"].strip()
        for entry in (entries if isinstance(entries, list) else ())
        if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    )


def parse_trigger_config(raw: dict[str, Any]) -> TriggersSettings:
    """Parse trigger config into settings, skipping invalid entries (#1117).

    Use :func:`parse_trigger_config_isolated` to learn which entries were
    skipped. Block-level errors still raise ``ValidationError``.
    """
    return parse_trigger_config_isolated(raw).settings


def log_invalid_triggers(
    invalid: Sequence[InvalidTrigger], *, phase: Literal["startup", "reload"]
) -> None:
    """Log ``triggers.trigger_invalid`` (ERROR) per skipped entry (#1117).

    ``error`` is the secret-free :func:`format_trigger_error` summary.
    """
    for item in invalid:
        logger.error(
            "triggers.trigger_invalid",
            kind=item.kind,
            trigger_id=item.trigger_id,
            error=item.error,
            phase=phase,
        )


def find_short_webhook_secrets(settings: TriggersSettings) -> list[str]:
    """Ids of bearer / HMAC webhooks whose secret is under
    :data:`MIN_WEBHOOK_SECRET_LENGTH` characters (#1117)."""
    return [wh.id for wh in settings.webhooks if _short_secret(wh)]


def warn_short_webhook_secrets(settings: TriggersSettings) -> list[str]:
    """Log ``triggers.webhook.short_secret`` for each short secret (#1117).

    A warning only in 0.36.1 (the config still loads); never logs the
    secret or its length. Returns the flagged webhook ids.
    """
    short = find_short_webhook_secrets(settings)
    for webhook_id in short:
        logger.warning(
            "triggers.webhook.short_secret",
            webhook_id=webhook_id,
            min_length=MIN_WEBHOOK_SECRET_LENGTH,
            hint=(
                f"Use a random secret of at least {MIN_WEBHOOK_SECRET_LENGTH} "
                "characters (e.g. `openssl rand -hex 32`). Short secrets are "
                'skipped with [triggers] webhook_defaults = "strict", the '
                f"default from {STRICT_WEBHOOK_DEFAULTS_RELEASE}."
            ),
        )
    return short


def warn_quiet_hours_without_timezone(settings: TriggersSettings) -> None:
    """#1568: ``quiet_hours`` with no zone means the host's local time, which
    in a container is usually UTC. Logged per trigger, per config load."""
    if settings.default_timezone is not None:
        return
    for trigger in (*settings.crons, *settings.webhooks):
        if trigger.quiet_hours is None or trigger.timezone is not None:
            continue
        logger.warning(
            "triggers.quiet_hours.no_timezone",
            kind="cron" if isinstance(trigger, CronConfig) else "webhook",
            trigger_id=trigger.id,
            quiet_hours=trigger.quiet_hours,
            hint=(
                "These quiet hours follow the host's local time. Set timezone "
                "on the trigger or [triggers] default_timezone."
            ),
        )


class TriggerChatFallback(NamedTuple):
    """A trigger whose ``project`` is bound to a chat it will NOT post to."""

    kind: Literal["cron", "webhook"]
    trigger_id: str
    project: str
    project_chat_id: int


def find_trigger_chat_fallbacks(
    settings: TriggersSettings,
    *,
    default_chat_id: int | None,
    project_chat_id: Callable[[str], int | None],
) -> list[TriggerChatFallback]:
    """Return triggers with a ``project`` but no ``chat_id`` (#894).

    Such a trigger posts to the transport's default ``chat_id``, not the
    project's bound chat, which surprises anyone who expects ``project =``
    to route the run. Routing is deliberately unchanged (existing crons may
    rely on it); this only finds the cases worth a warning: the project has
    a bound chat and it differs from the default chat.
    """
    found: list[TriggerChatFallback] = []
    triggers: list[tuple[Literal["cron", "webhook"], CronConfig | WebhookConfig]] = [
        *(("cron", c) for c in settings.crons),
        *(("webhook", w) for w in settings.webhooks),
    ]
    for kind, trigger in triggers:
        if trigger.project is None or trigger.chat_id is not None:
            continue
        bound = project_chat_id(trigger.project)
        if bound is None or bound == default_chat_id:
            continue
        found.append(TriggerChatFallback(kind, trigger.id, trigger.project, bound))
    return found


def warn_trigger_chat_fallbacks(
    settings: TriggersSettings,
    *,
    default_chat_id: int | None,
    project_chat_id: Callable[[str], int | None],
    warned: set[TriggerChatFallback],
) -> list[TriggerChatFallback]:
    """Log ``trigger.cron.chat_fallback`` / ``trigger.webhook.chat_fallback``
    once per finding (#894).

    *warned* carries the findings already logged by this process, so a
    config hot-reload doesn't repeat the warning; a changed finding (new
    trigger, different project or project chat) is logged again. Returns
    the newly logged findings.
    """
    new: list[TriggerChatFallback] = []
    for item in find_trigger_chat_fallbacks(
        settings, default_chat_id=default_chat_id, project_chat_id=project_chat_id
    ):
        if item in warned:
            continue
        warned.add(item)
        new.append(item)
        id_field = "cron_id" if item.kind == "cron" else "webhook_id"
        logger.warning(
            f"trigger.{item.kind}.chat_fallback",
            **{id_field: item.trigger_id},
            project=item.project,
            project_chat_id=item.project_chat_id,
            default_chat_id=default_chat_id,
            hint=(
                f"This {item.kind} has project = {item.project!r} but no "
                "chat_id, so it posts to the transport default chat_id, not "
                "the project's chat. Add chat_id to send it to the project's "
                "chat."
            ),
        )
    return new
