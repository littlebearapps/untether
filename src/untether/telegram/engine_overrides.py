from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

import msgspec

from ..runners.codex_reads import CODEX_REASONING_VOCAB
from ..runners.run_options import EngineRunOptions
from ..utils.engine_argv import reasoning_problem

OverrideSource = Literal["topic_override", "chat_default", "default"]

# Fallback for engines without an entry below (they don't support reasoning).
# #416: every allowed tuple must only hold levels that have a /config button.
REASONING_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
REASONING_SUPPORTED_ENGINES = frozenset(
    {"claude", "codex", "antigravity", "pi", "opencode"}
)
# #1519: OpenCode's `run --variant` names are provider-specific and there is
# no list to check against, so any safe token passes (its tuple below is only
# the suggestions /reasoning and /config show).
FREE_FORM_REASONING_ENGINES = frozenset({"opencode"})

_ENGINE_REASONING_LEVELS: dict[str, tuple[str, ...]] = {
    "claude": ("low", "medium", "high", "xhigh", "max"),
    # #846: Codex's whole vocabulary (low … persistent, no retired `minimal`,
    # #416); each model's own levels come from `model/list` via
    # runners/codex_reads (``codex_reasoning_levels``). Pinned by
    # test_codex_cli_schema_drift.py (::test_bundled_catalogue_has_no_minimal,
    # ::test_bundled_levels_are_in_untether_vocabulary).
    "codex": CODEX_REASONING_VOCAB,
    # #558 (D29), #1475: the ceiling for agy's buttons is `agy --effort`'s
    # own list (1.5.25: Gemini 4 Neon and Hydrogen take xhigh, Carbon tops out
    # at high), and /config narrows it per model from a cached
    # `agy -p /effort` probe. Pinned by test_antigravity_cli_schema_drift.py
    # (::test_effort_values_superset, ::test_default_model_efforts).
    "antigravity": ("low", "medium", "high", "xhigh", "max"),
    # #1519: Pi 1.7.0 `--thinking` (VALID_THINKING_LEVELS in its cli/args.js).
    "pi": ("off", "minimal", "low", "medium", "high", "xhigh", "max"),
    # #1519: suggestions only (FREE_FORM_REASONING_ENGINES): the effort names
    # OpenCode 1.19.6's bundled model catalogue uses.
    "opencode": ("minimal", "low", "medium", "high", "xhigh", "max"),
}

# What /config offers for agy when the `-p /effort` probe can't answer.
AGY_FALLBACK_LEVELS: tuple[str, ...] = ("low", "medium", "high")


# #846: what the Codex page offers when the catalogue can't be read; every
# listed model supports these (test_listed_models_support_untether_codex_levels).
CODEX_FALLBACK_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh")
_CODEX_CMD = "codex"  # build_runner's command; the read caches key on it


def codex_cached_levels(model: str | None) -> tuple[str, ...] | None:
    """The levels *model* (None: Codex's effective model) lists in the
    cached catalogue, or None. Peek only: never spawns."""
    from ..runners.codex_reads import peek_levels

    return peek_levels(_CODEX_CMD, model)


def codex_reasoning_levels(model: str | None) -> tuple[str, ...]:
    """What a *run* accepts: the cached levels, else the whole vocabulary, so
    a level saved earlier isn't dropped just because nothing is cached. What
    can be set is ``commands.config.model_reasoning_levels`` (#1700)."""
    return codex_cached_levels(model) or CODEX_REASONING_VOCAB


# Engines whose question buttons need nothing on the host. Antigravity's
# need Untether's agy plugin (#980): ``ask_questions_supported`` decides.
ASK_QUESTIONS_SUPPORTED_ENGINES = frozenset({"claude"})


def ask_questions_supported(
    engine: str | None, cwd: object = None, *, transport: str | None = None
) -> bool:
    """Capability-driven (#980, D23): Claude always; Antigravity when
    Untether's agy plugin is installed (and, when *cwd*'s ``-p /hooks``
    check already ran, it passed); Codex on the app-server transport only
    (#965: Plan mode's ``requestUserInput``; exec never asks). Cheap: never
    runs agy."""
    if engine in ASK_QUESTIONS_SUPPORTED_ENGINES:
        return True
    if engine == "codex":
        return transport == "app-server"
    if engine != "antigravity":
        return False
    from pathlib import Path

    from ..antigravity import gate_plugin, gate_precheck

    if not gate_plugin.installed_ready():
        return False
    latest = gate_precheck.latest(cwd if isinstance(cwd, Path) else None)
    return latest is None or latest.ok


# #558 (D23): engines with an `ExitPlanMode` tool — the only ones whose
# preamble carries the plan-mode requirements block.
PLAN_EXIT_TOOL_ENGINES = frozenset({"claude"})

PERMISSION_MODE_SUPPORTED_ENGINES = frozenset(
    {"claude", "codex", "antigravity", "gemini"}
)


def diff_preview_supported(
    engine: str | None, cwd: object = None, *, transport: str | None = None
) -> bool:
    """Claude always; Antigravity wherever Ask me can run (#1090): the toggle
    only changes Ask me's approval cards, and Ask me needs the same agy
    plugin as Ask mode. Codex on the app-server transport only (#963): exec
    never asks, so it has no card to show a diff on."""
    return ask_questions_supported(engine, cwd, transport=transport)


# Engines with a subscription-usage footer. Each needs an entry in
# ``runner_bridge.SUBSCRIPTION_FOOTERS`` (#979): this set also shows the
# /config → Cost & usage toggle, which does nothing without one.
SUBSCRIPTION_USAGE_SUPPORTED_ENGINES = frozenset({"claude", "antigravity", "codex"})

# #423: the per-chat Web search setting (Codex's `web_search` key).
WEB_SEARCH_SUPPORTED_ENGINES = frozenset({"codex"})

API_COST_SUPPORTED_ENGINES = frozenset({"claude", "opencode", "gemini", "amp"})

# /loop and ScheduleWakeup observation (#289) is Claude-only — other engines
# don't have session-scoped scheduling tools.
LOOP_SUPPORTED_ENGINES = frozenset({"claude"})


class EngineOverrides(msgspec.Struct, forbid_unknown_fields=False):
    model: str | None = None
    reasoning: str | None = None
    permission_mode: str | None = None
    ask_questions: bool | None = None
    diff_preview: bool | None = None
    show_api_cost: bool | None = None
    show_subscription_usage: bool | None = None
    show_resume_line: bool | None = None
    show_info_line: bool | None = None
    budget_enabled: bool | None = None
    budget_auto_cancel: bool | None = None
    loop_enabled: bool | None = None
    web_search: bool | None = None


def with_override(
    current: EngineOverrides | None, **changes: object
) -> EngineOverrides:
    """Copy *current* (or an empty override) with *changes* applied.

    Setters must use this rather than rebuilding ``EngineOverrides`` field by
    field: a field left out of a rebuild is silently cleared (#903).
    """
    return msgspec.structs.replace(current or EngineOverrides(), **changes)


@dataclass(frozen=True, slots=True)
class OverrideValueResolution:
    value: str | None
    source: OverrideSource
    topic_value: str | None
    chat_value: str | None


def normalize_override_value(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def migrate_legacy_permission_mode(engine: str, mode: str | None) -> str | None:
    """Rewrite pre-0.35.5rc8 Claude ``auto`` prefs to ``plan-auto`` (#741).

    Stored chat prefs were only ever written by Untether's own ``/planmode``
    and ``/config`` buttons, so an ``auto`` there unambiguously meant the
    plan-gate sugar — migrating it preserves the behaviour the user chose.
    Hand-authored TOML is deliberately NOT migrated: there ``auto`` now means
    the CLI's own auto mode, and the runner logs a one-shot WARN instead.

    Claude-only by construction: ``auto`` is a legitimate, differently-meaning
    value for Codex, so it must not be rewritten there.
    """
    from ..runners.run_options import (
        CLAUDE_PLAN_AUTO_MODE,
        LEGACY_CLAUDE_PLAN_AUTO_MODE,
    )

    if engine == "claude" and mode == LEGACY_CLAUDE_PLAN_AUTO_MODE:
        return CLAUDE_PLAN_AUTO_MODE
    return mode


def migrate_legacy_overrides(
    engine: str, overrides: EngineOverrides | None
) -> EngineOverrides | None:
    """Apply :func:`migrate_legacy_permission_mode` to a stored override."""
    if overrides is None:
        return None
    migrated = migrate_legacy_permission_mode(engine, overrides.permission_mode)
    if migrated == overrides.permission_mode:
        return overrides
    return msgspec.structs.replace(overrides, permission_mode=migrated)


def normalize_overrides(overrides: EngineOverrides | None) -> EngineOverrides | None:
    if overrides is None:
        return None
    model = normalize_override_value(overrides.model)
    reasoning = normalize_override_value(overrides.reasoning)
    permission_mode = normalize_override_value(overrides.permission_mode)
    ask_questions = overrides.ask_questions
    diff_preview = overrides.diff_preview
    show_api_cost = overrides.show_api_cost
    show_subscription_usage = overrides.show_subscription_usage
    show_resume_line = overrides.show_resume_line
    show_info_line = overrides.show_info_line
    budget_enabled = overrides.budget_enabled
    budget_auto_cancel = overrides.budget_auto_cancel
    loop_enabled = overrides.loop_enabled
    web_search = overrides.web_search
    if (
        model is None
        and reasoning is None
        and permission_mode is None
        and ask_questions is None
        and diff_preview is None
        and show_api_cost is None
        and show_subscription_usage is None
        and show_resume_line is None
        and show_info_line is None
        and budget_enabled is None
        and budget_auto_cancel is None
        and loop_enabled is None
        and web_search is None
    ):
        return None
    return EngineOverrides(
        model=model,
        reasoning=reasoning,
        permission_mode=permission_mode,
        ask_questions=ask_questions,
        diff_preview=diff_preview,
        show_api_cost=show_api_cost,
        show_subscription_usage=show_subscription_usage,
        show_resume_line=show_resume_line,
        show_info_line=show_info_line,
        budget_enabled=budget_enabled,
        budget_auto_cancel=budget_auto_cancel,
        loop_enabled=loop_enabled,
        web_search=web_search,
    )


def merge_overrides(
    topic_override: EngineOverrides | None,
    chat_override: EngineOverrides | None,
) -> EngineOverrides | None:
    topic = normalize_overrides(topic_override)
    chat = normalize_overrides(chat_override)
    if topic is None and chat is None:
        return None
    model = None
    reasoning = None
    permission_mode = None
    if topic is not None and topic.model is not None:
        model = topic.model
    elif chat is not None:
        model = chat.model
    if topic is not None and topic.reasoning is not None:
        reasoning = topic.reasoning
    elif chat is not None:
        reasoning = chat.reasoning
    if topic is not None and topic.permission_mode is not None:
        permission_mode = topic.permission_mode
    elif chat is not None:
        permission_mode = chat.permission_mode
    ask_questions = None
    if topic is not None and topic.ask_questions is not None:
        ask_questions = topic.ask_questions
    elif chat is not None:
        ask_questions = chat.ask_questions
    diff_preview = None
    if topic is not None and topic.diff_preview is not None:
        diff_preview = topic.diff_preview
    elif chat is not None:
        diff_preview = chat.diff_preview
    show_api_cost = None
    if topic is not None and topic.show_api_cost is not None:
        show_api_cost = topic.show_api_cost
    elif chat is not None:
        show_api_cost = chat.show_api_cost
    show_subscription_usage = None
    if topic is not None and topic.show_subscription_usage is not None:
        show_subscription_usage = topic.show_subscription_usage
    elif chat is not None:
        show_subscription_usage = chat.show_subscription_usage
    show_resume_line = None
    if topic is not None and topic.show_resume_line is not None:
        show_resume_line = topic.show_resume_line
    elif chat is not None:
        show_resume_line = chat.show_resume_line
    show_info_line = None
    if topic is not None and topic.show_info_line is not None:
        show_info_line = topic.show_info_line
    elif chat is not None:
        show_info_line = chat.show_info_line
    budget_enabled = None
    if topic is not None and topic.budget_enabled is not None:
        budget_enabled = topic.budget_enabled
    elif chat is not None:
        budget_enabled = chat.budget_enabled
    budget_auto_cancel = None
    if topic is not None and topic.budget_auto_cancel is not None:
        budget_auto_cancel = topic.budget_auto_cancel
    elif chat is not None:
        budget_auto_cancel = chat.budget_auto_cancel
    loop_enabled = None
    if topic is not None and topic.loop_enabled is not None:
        loop_enabled = topic.loop_enabled
    elif chat is not None:
        loop_enabled = chat.loop_enabled
    web_search = None
    if topic is not None and topic.web_search is not None:
        web_search = topic.web_search
    elif chat is not None:
        web_search = chat.web_search
    return normalize_overrides(
        EngineOverrides(
            model=model,
            reasoning=reasoning,
            permission_mode=permission_mode,
            ask_questions=ask_questions,
            diff_preview=diff_preview,
            show_api_cost=show_api_cost,
            show_subscription_usage=show_subscription_usage,
            show_resume_line=show_resume_line,
            show_info_line=show_info_line,
            budget_enabled=budget_enabled,
            budget_auto_cancel=budget_auto_cancel,
            loop_enabled=loop_enabled,
            web_search=web_search,
        )
    )


def resolve_override_value(
    *,
    topic_override: EngineOverrides | None,
    chat_override: EngineOverrides | None,
    field: Literal["model", "reasoning"],
) -> OverrideValueResolution:
    topic_value = normalize_override_value(
        getattr(topic_override, field, None) if topic_override is not None else None
    )
    chat_value = normalize_override_value(
        getattr(chat_override, field, None) if chat_override is not None else None
    )
    if topic_value is not None:
        return OverrideValueResolution(
            value=topic_value,
            source="topic_override",
            topic_value=topic_value,
            chat_value=chat_value,
        )
    if chat_value is not None:
        return OverrideValueResolution(
            value=chat_value,
            source="chat_default",
            topic_value=topic_value,
            chat_value=chat_value,
        )
    return OverrideValueResolution(
        value=None,
        source="default",
        topic_value=topic_value,
        chat_value=chat_value,
    )


def allowed_reasoning_levels(engine: str) -> tuple[str, ...]:
    return _ENGINE_REASONING_LEVELS.get(engine, REASONING_LEVELS)


def supports_reasoning(engine: str) -> bool:
    return engine in REASONING_SUPPORTED_ENGINES


def reasoning_level_allowed(engine: str, level: str) -> bool:
    """Engine-wide check of a level (per-model narrowing is separate).
    #1519: OpenCode takes any safe token as a provider-specific variant."""
    if engine in FREE_FORM_REASONING_ENGINES:
        return reasoning_problem(level) is None
    return level in allowed_reasoning_levels(engine)


def drop_unsupported_reasoning(
    engine: str, options: EngineRunOptions | None
) -> EngineRunOptions | None:
    """#416: drop a stored reasoning level the engine no longer allows.

    A chat or topic can hold a level saved before it was retired (Codex
    ``minimal``). The run uses the engine default instead, and
    ``ignored_reasoning`` carries the dropped level so the executor can tell
    the user. Engines without reasoning support are left alone (the executor
    notes and ignores their override). Pure and idempotent — it runs on every
    resolution, including the live follow-up / steer option comparisons, so
    it must not log.
    """
    if options is None or not options.reasoning:
        return options
    if not supports_reasoning(engine):
        return options
    if (
        options.reasoning in codex_reasoning_levels(options.model)
        if engine == "codex"
        else reasoning_level_allowed(engine, options.reasoning)
    ):
        return options
    return replace(options, reasoning=None, ignored_reasoning=options.reasoning)


_ENGINE_REASONING_LABEL: dict[str, str] = {
    "claude": "Effort",
    "codex": "Reasoning",
    "pi": "Thinking",
    "antigravity": "Effort",
}


def get_reasoning_label(engine: str) -> str:
    """Return the engine's own term for reasoning depth (e.g. Effort, Thinking)."""
    return _ENGINE_REASONING_LABEL.get(engine, "Reasoning")


def get_engine_default_model(engine: str) -> str | None:
    """#475: read the engine's own default model from its settings file.

    Mirrors :func:`get_engine_default_reasoning` (#272). Returns the resolved
    model string (matching what the run footer shows) or None when the engine
    auto-routes / has no authoritative settings file — callers fall back to
    the static ``_ENGINE_MODEL_HINTS`` placeholder in that case.
    """
    import json
    from pathlib import Path

    if engine == "opencode":
        settings_path = Path.home() / ".config" / "opencode" / "opencode.json"
        try:
            data = json.loads(settings_path.read_text())
            model = data.get("model")
            if isinstance(model, str) and model:
                return model
        except (OSError, json.JSONDecodeError, TypeError):
            return None
        return None
    if engine == "pi":
        from ..runners.pi import pi_agent_dir

        settings_path = pi_agent_dir() / "settings.json"
        try:
            data = json.loads(settings_path.read_text())
            provider = data.get("defaultProvider")
            model = data.get("defaultModel")
            if isinstance(model, str) and model:
                if isinstance(provider, str) and provider:
                    return f"{provider}/{model}"
                return model
        except (OSError, json.JSONDecodeError, TypeError):
            return None
        return None
    if engine == "codex":
        # #846/#1360: Codex's own config/read + model/list, if a read is
        # cached (page open, /usage, warm-up). Never spawns on a label.
        from ..runners.codex_reads import peek_effective_model

        return peek_effective_model(_CODEX_CMD, None)
    # claude/gemini auto-route; amp derives from mode — no stable
    # settings-file source, keep the static hint. antigravity: agy's own
    # settings file is never read (D33), so the static hint too.
    return None


def get_engine_default_reasoning(engine: str) -> str | None:
    """Read the engine's own default reasoning/effort level from its settings file.

    Returns the level string (e.g. "high") or None if unknown.
    """
    import json
    from pathlib import Path

    if engine == "claude":
        settings_path = Path.home() / ".claude" / "settings.json"
        try:
            data = json.loads(settings_path.read_text())
            level = data.get("effortLevel")
            if isinstance(level, str) and level:
                return level
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            return None
    if engine == "codex":
        from ..runners.codex_reads import peek_catalogue

        catalogue = peek_catalogue(_CODEX_CMD)
        return codex_default_level(catalogue, None) if catalogue else None
    return None


def codex_default_level(catalogue: object, model: str | None) -> str | None:
    """#846: Codex's default for *model* (None: the effective model) — the
    config's ``model_reasoning_effort`` when the model lists it, else the
    model's ``defaultReasoningEffort``."""
    from ..runners.codex_reads import CodexCatalogue, effective_model

    if not isinstance(catalogue, CodexCatalogue):
        return None
    info = catalogue.models.get(model or effective_model(catalogue) or "")
    if info is None:
        return None
    effort = catalogue.config.effort if catalogue.config else None
    return effort if effort in info.levels else info.default_level
