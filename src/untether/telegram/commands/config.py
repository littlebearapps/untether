"""Command backend for inline settings menu via /config."""

from __future__ import annotations

import datetime
import html
import re
import time
from typing import TYPE_CHECKING, Any, Literal

import anyio

from ...commands import CommandBackend, CommandContext, CommandResult
from ...ids import DEPRECATED_ENGINES
from ...logging import get_logger
from ...runners.run_options import CLAUDE_PLAN_AUTO_MODE, is_claude_prompting_mode
from ...transport import RenderedMessage
from ...utils.error_display import NO_CONFIG_PATH, redact_url_secrets
from . import _antigravity_mode_text as agy_mode
from ._permission_mode_text import (
    APPLY_TIMING_TEXT,
    BUTTON_MODES,
    CLAUDE_MODE_TEXT,
    NO_OVERRIDE_HINT,
    NO_OVERRIDE_LABEL,
    NO_OVERRIDE_TEXT,
    cli_name_suffix,
    mode_display,
)
from .overrides import HOST_SETTINGS_ADMIN_GATE, SETTINGS_ADMIN_GATE, AdminGate

if TYPE_CHECKING:
    from ...context import RunContext
    from ...transport_runtime import TransportRuntime

logger = get_logger(__name__)

# #296: the help centre is the marketing-site docs sync
# (littlebearapps.com ``scripts/docs-sync.config.ts``): every top-level page in
# docs/{tutorials,how-to,reference,explanation,faq} is published flat at
# ``/help/untether/<file-stem>/``, synced from ``master``.  Anchors are
# GitHub-slugger heading ids; Zensical ``{#id}`` attr_list ids are NOT
# honoured there, so never link one.  ``tests/test_config_help_links.py``
# maps every rendered link to exactly one doc file + heading.
_HELP_BASE = "https://littlebearapps.com/help/untether/"
_BUG_REPORT_URL = (
    "https://github.com/littlebearapps/untether/issues/new?template=bug_report.yml"
)


def _help_url(slug: str, anchor: str | None = None) -> str:
    """Help-centre URL for a doc file stem (optionally with a heading anchor)."""
    url = f"{_HELP_BASE}{slug}/"
    return f"{url}#{anchor}" if anchor else url


def _learn_more(slug: str, anchor: str | None = None, label: str = "Learn more") -> str:
    """``📖 Learn more`` line linking a help-centre page."""
    return f'📖 <a href="{_help_url(slug, anchor)}">{label}</a>'


def _is_callback(ctx: CommandContext) -> bool:
    """Detect if this invocation is a callback (edit in-place) vs text command."""
    return ctx.text.startswith("config:")


async def _respond(
    ctx: CommandContext,
    text: str,
    buttons: list[list[dict[str, str]]],
) -> None:
    """Send a new message or edit the existing one with inline keyboard."""
    msg = RenderedMessage(
        text=text,
        extra={
            "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": buttons},
        },
    )
    if _is_callback(ctx):
        await ctx.executor.edit(ctx.message, msg)
    else:
        await ctx.executor.send(msg, reply_to=ctx.message, notify=True)


def _check(label: str, *, active: bool) -> str:
    """Add checkmark prefix if active."""
    return f"✓ {label}" if active else label


# #896: the per-chat ``budget_auto_cancel`` toggle (TOML key ``auto_cancel``).
_STOP_AT_LIMIT = "Stop at limit"
_STOP_AT_LIMIT_HELP = (
    "Stops new runs once the daily budget is reached and ends a session after "
    "the reply that passes the per-run budget. It can't interrupt a reply in "
    "progress."
)


def _toggle_row(
    label: str,
    *,
    current: bool | None,
    default: bool | None,
    on_data: str,
    off_data: str,
    clr_data: str,
    compact: bool = False,
) -> list[dict[str, str]]:
    """Build a 3-button selection row: [On] [Off] [Clear] with ✓ on active.

    When *compact* is False (single-toggle pages), buttons show just On/Off.
    When *compact* is True (multi-toggle pages), buttons include the label.
    A *default* of None means "unset is neither on nor off" (#1115): with no
    override, neither button is ticked.
    """
    effective = current if current is not None else default
    on_active = effective is not None and bool(effective)
    off_active = effective is not None and not effective
    if compact:
        on_text = _check(f"{label}: on", active=on_active)
        off_text = _check(f"{label}: off", active=off_active)
    else:
        on_text = _check("On", active=on_active)
        off_text = _check("Off", active=off_active)
    return [
        {"text": on_text, "callback_data": on_data},
        {"text": off_text, "callback_data": off_data},
        {"text": "Clear", "callback_data": clr_data},
    ]


async def _resolve_effective_engine(
    ctx: CommandContext,
) -> tuple[str, str]:
    """Resolve effective engine and display label for a chat.

    Resolution order: chat override → project default → global default.

    Returns ``(engine_id, label)`` where *label* is e.g. ``"codex"`` or
    ``"claude (default)"`` (annotated when effective == global default).
    """
    from ..chat_prefs import shared_prefs_store

    chat_id = ctx.message.channel_id
    global_default = ctx.runtime.default_engine

    chat_override = None
    if ctx.config_path is not None:
        prefs = shared_prefs_store(ctx.config_path)
        chat_override = await prefs.get_default_engine(chat_id)

    if chat_override is not None:
        effective = chat_override
    else:
        project_default = None
        context = ctx.runtime.default_context_for_chat(chat_id)
        if context is not None:
            project_default = ctx.runtime.project_default_engine(context)
        effective = project_default if project_default is not None else global_default

    label = f"{effective} (default)" if effective == global_default else effective
    return effective, label


# ---------------------------------------------------------------------------
# Home page
# ---------------------------------------------------------------------------

_HOME_HINTS: dict[str, dict[str, str]] = {
    "pm": {
        # #747: Claude hints come from the shared permission-mode table
        # (on/off/plan-auto/auto/manual/dontAsk/bypassPermissions).
        **{text.ui_name: text.hint for text in CLAUDE_MODE_TEXT.values()},
        NO_OVERRIDE_LABEL: NO_OVERRIDE_HINT,
        "full auto": "Codex's own sandbox",
        "safe": "read-only sandbox",
        "full access": "all tools approved",
        # #558 D21: Antigravity (shares "full access" above).
        **{
            text.label: text.hint
            for text in agy_mode.ANTIGRAVITY_MODE_TEXT.values()
            if text.label != "full access"
        },
        "edit files": "files ok, no shell",
        "read-only": "write tools blocked",
    },
    "aq": {
        "on": "interactive questions",
        "off": "agent guesses",
    },
    "dp": {
        # #1115: unset is its own state — cards show the diff, but nothing
        # is held for a preview (Claude and agy gate only on ``is True``).
        "on": "edits ask first",
        "off": "buttons only",
        "default": "diffs on cards",
    },
    "vb": {
        "on": "detailed progress",
        "off": "compact progress",
    },
    "tr": {"all": "respond to everything", "mentions": "@mention only"},
    "fu": {"queue": "wait for the run", "steer": "fold into the run"},
    "md": {"default": "from CLI settings"},
    "rs": {"default": "from CLI settings"},
}

# Engine-specific default model hints shown when no model override is set.
# #475: static placeholders — _engine_model_hint() prefers the engine's real
# resolved default (get_engine_default_model) and only falls back to these.
_ENGINE_MODEL_HINTS: dict[str, str] = {
    "claude": "from CLI settings",
    # #1360: never a guessed model name; the real one comes from Codex's own
    # config/catalogue read (get_engine_default_model) once it is cached.
    "codex": "from Codex config",
    "gemini": "auto (routes Flash ↔ Pro)",
    "amp": "smart mode (Opus 4.6)",
    "opencode": "provider/model (e.g. openai/gpt-4o)",
    "pi": "from provider config",
    # #558 (D29): never guessed from agy's settings file; `-p /model` would
    # spawn agy on a page render.
    "antigravity": "agy default (run agy models on the host to list them)",
}


def _shown_model(model: str) -> str:
    """A model id as an HTML page shows it: a URL's login details and query
    values masked (#1161), then escaped."""
    return html.escape(redact_url_secrets(model))


def _engine_model_hint(engine: str) -> str:
    """#475: the engine's resolved default model (matching the run footer),
    falling back to the static placeholder when unresolvable. HTML-safe."""
    from ..engine_overrides import get_engine_default_model

    resolved = get_engine_default_model(engine)
    if resolved is not None:
        return _shown_model(resolved)
    return _ENGINE_MODEL_HINTS.get(engine, "from CLI settings")


# Map "default" to effective value for settings with known defaults.
# Not "dp" (#1115): unset Diff preview is neither on nor off, so it stays
# "default".
_DEFAULT_EFFECTIVE: dict[str, str] = {
    "aq": "on",
    "vb": "off",
}


def _resolve_default(setting: str, value: str) -> str:
    """Replace 'default' with the effective value when known."""
    if value == "default" and setting in _DEFAULT_EFFECTIVE:
        return _DEFAULT_EFFECTIVE[setting]
    return value


def _home_hint(setting: str, value: str) -> str:
    """Return a micro-description suffix for the home page, or empty string."""
    resolved = _resolve_default(setting, value)
    hint = _HOME_HINTS.get(setting, {}).get(resolved, "")
    return f"  · {hint}" if hint else ""


def _footer_defaults() -> Any:
    """The ``[footer]`` settings a chat without its own override gets."""
    from ...settings import FooterSettings, load_settings_if_exists

    try:
        result = load_settings_if_exists()
        return result[0].footer if result else FooterSettings()
    except (OSError, ValueError, KeyError):
        return FooterSettings()


async def _page_home(ctx: CommandContext) -> None:
    from ..chat_prefs import shared_prefs_store
    from ..engine_overrides import (
        API_COST_SUPPORTED_ENGINES,
        PERMISSION_MODE_SUPPORTED_ENGINES,
        SUBSCRIPTION_USAGE_SUPPORTED_ENGINES,
        ask_questions_supported,
        diff_preview_supported,
        get_engine_default_reasoning,
        get_reasoning_label,
        supports_reasoning,
    )
    from .verbose import get_verbosity_override

    chat_id = ctx.message.channel_id
    config_path = ctx.config_path

    current_engine, engine_label = await _resolve_effective_engine(ctx)

    pm_label = "—"
    listen_label = "all"
    followup_label = _followup_default()
    followup_chat: str | None = None
    model_label = "default"
    reasoning_label = "default"
    rs_ignored: str | None = None
    aq_label = "default"
    dp_label = "default"
    dp_hint_text: str | None = None
    agy_value: str | None = None
    cu_label = "default"
    _cu_ac: bool | None = None
    _cu_su: bool | None = None
    engine_override = None
    pm_source = ""

    if config_path is not None:
        prefs = shared_prefs_store(config_path)
        engine_override = await prefs.get_engine_override(chat_id, current_engine)
        pm = engine_override.permission_mode if engine_override else None
        if current_engine == "claude":
            # #747: only acceptEdits is "off"; hand-stored modes show their name.
            pm_label = NO_OVERRIDE_LABEL if pm is None else mode_display(pm)[0]
        elif current_engine == "codex":
            pm_label = _codex_pm_label(pm, _codex_transport(ctx))
        elif current_engine == "antigravity":
            # #558 REVIEW M4: same resolver as the permission page, so a TOML
            # Full access shows on both.
            agy_value, agy_source = await agy_mode.antigravity_effective_mode(
                prefs, chat_id, ctx.runtime
            )
            pm_label = agy_mode.antigravity_mode_label(agy_value)
            pm_source = agy_mode.source_suffix(agy_source)
        elif current_engine == "gemini":
            if pm == "yolo":
                pm_label = "full access"
            elif pm == "auto_edit":
                pm_label = "edit files"
            else:
                pm_label = "read-only"

        listen = await prefs.get_listen_mode(chat_id)
        listen_label = listen or "all"

        followup_chat = await prefs.get_followup_mode(chat_id)
        if followup_chat is not None:
            followup_label = followup_chat

        # Model override for current engine
        if engine_override and engine_override.model:
            model_label = engine_override.model

        # Reasoning override for current engine (#416: a retired level
        # renders as the default it actually runs on)
        if engine_override and engine_override.reasoning:
            effective_rs, ignored_rs = _effective_reasoning(
                current_engine, engine_override.reasoning
            )
            if effective_rs:
                reasoning_label = effective_rs
            rs_ignored = ignored_rs

        # Ask questions override for current engine
        if engine_override and engine_override.ask_questions is not None:
            aq_label = "on" if engine_override.ask_questions else "off"

        # Diff preview override for current engine
        if engine_override and engine_override.diff_preview is not None:
            dp_label = "on" if engine_override.diff_preview else "off"
        if current_engine == "claude" and dp_label == "on":
            dp_hint_text = _claude_dp_on_hint(
                _claude_resolved_mode(engine_override, ctx.runtime)
            )
        elif current_engine == "antigravity":
            dp_hint_text = _agy_dp_hint(agy_value)

        # Cost & usage overrides — resolution deferred until has_api_cost is known
        _cu_ac = engine_override.show_api_cost if engine_override else None
        _cu_su = engine_override.show_subscription_usage if engine_override else None

    verbose = get_verbosity_override(chat_id)
    if verbose == "verbose":
        verbose_label = "on"
    elif verbose == "compact":
        verbose_label = "off"
    else:
        verbose_label = "default"

    show_plan_mode = current_engine in PERMISSION_MODE_SUPPORTED_ENGINES
    show_reasoning = supports_reasoning(current_engine)
    codex_transport = _codex_transport(ctx) if current_engine == "codex" else None
    show_ask_questions = ask_questions_supported(
        current_engine, transport=codex_transport
    )
    show_diff_preview = diff_preview_supported(
        current_engine, transport=codex_transport
    )
    # #423: Codex's per-chat Web search; hidden when a cached read says the
    # provider can't search (the home page never reads).
    show_web_search = False
    ws_label = "Codex default"
    if current_engine == "codex":
        from ...runners.codex_reads import peek_catalogue

        show_web_search = _ws_offered(peek_catalogue("codex"))[0]
        ws_label = _ws_label(engine_override.web_search if engine_override else None)
    show_cost_usage = (
        current_engine in API_COST_SUPPORTED_ENGINES
        or current_engine in SUBSCRIPTION_USAGE_SUPPORTED_ENGINES
    )
    has_api_cost = current_engine in API_COST_SUPPORTED_ENGINES
    has_sub_usage = current_engine in SUBSCRIPTION_USAGE_SUPPORTED_ENGINES

    # Resolve cost & usage label to effective values
    _footer_cfg = _footer_defaults()
    if show_cost_usage:
        _eff_ac = _cu_ac if _cu_ac is not None else _footer_cfg.show_api_cost
        _eff_su = _cu_su if _cu_su is not None else _footer_cfg.show_subscription_usage
        parts: list[str] = []
        if has_api_cost:
            parts.append(f"cost {'on' if _eff_ac else 'off'}")
        if has_sub_usage:
            parts.append(f"sub {'on' if _eff_su else 'off'}")
        if parts:
            cu_label = ", ".join(parts)

    lines = [
        "\N{DOG} <b>Untether settings</b>",
        "",
    ]

    # Resolve "default" to effective values where known.
    aq_display = _resolve_default("aq", aq_label)
    dp_display = _resolve_default("dp", dp_label)
    vb_display = _resolve_default("vb", verbose_label)

    # --- Agent controls ---
    if show_plan_mode:
        if current_engine == "claude":
            lines.append("<b>Agent controls</b> <i>(Claude Code)</i>")
            lines.append(
                f"Permission mode: <b>{pm_label}</b>{_home_hint('pm', pm_label)}"
            )
            if show_ask_questions:
                lines.append(
                    f"Ask mode: <b>{aq_display}</b>{_home_hint('aq', aq_label)}"
                )
            if show_diff_preview:
                # #1147: what On holds depends on the permission mode.
                lines.append(
                    f"Diff preview: <b>{dp_display}</b>"
                    f"{_dp_home_suffix(dp_hint_text, dp_label)}"
                )
        elif current_engine == "codex":
            lines.append("<b>Agent controls</b> <i>(Codex CLI)</i>")
            codex_hint = _CODEX_HOME_HINTS.get(pm_label)
            pm_hint = f"  · {codex_hint}" if codex_hint else _home_hint("pm", pm_label)
            lines.append(f"Approval policy: <b>{pm_label}</b>{pm_hint}")
            if show_ask_questions:
                # #965: app-server only.
                lines.append(
                    f"{_CODEX_ASK_LABEL}: <b>{aq_display}</b>"
                    f"{_home_hint('aq', aq_label)}"
                )
            if show_diff_preview:
                lines.append(f"Diff preview: <b>{dp_display}</b>")  # #963
            if show_web_search:
                lines.append(f"Web search: <b>{ws_label}</b>")
        elif current_engine == "antigravity":
            lines.append("<b>Agent controls</b> <i>(Antigravity CLI)</i>")
            lines.append(
                f"Permission mode: <b>{pm_label}</b>{pm_source}"
                f"{_home_hint('pm', pm_label)}"
            )
            if show_ask_questions:
                # #980: Untether's agy plugin is installed.
                lines.append(
                    f"Ask mode: <b>{aq_display}</b>{_home_hint('aq', aq_label)}"
                )
            if show_diff_preview:
                # #1090: Ask me's approval cards (same plugin predicate);
                # #1167: the hint follows the chat's Permission mode.
                lines.append(
                    f"Diff preview: <b>{dp_display}</b>"
                    f"{_dp_home_suffix(dp_hint_text, dp_label)}"
                )
        elif current_engine == "gemini":
            lines.append("<b>Agent controls</b> <i>(Gemini CLI)</i>")
            lines.append(
                f"Approval mode: <b>{pm_label}</b>{_home_hint('pm', pm_label)}"
            )
        lines.append("")

    # --- Resume line ---
    _resume_default = True
    try:
        from ...settings import load_settings_if_exists as _load_rl_cfg

        _rl_result = _load_rl_cfg()
        if _rl_result is not None:
            _resume_default = _rl_result[0].transports.telegram.show_resume_line
    except (OSError, ValueError, KeyError):
        pass

    if engine_override and engine_override.show_resume_line is not None:
        rl_label = "on" if engine_override.show_resume_line else "off"
    else:
        rl_label = "on" if _resume_default else "off"

    il = engine_override.show_info_line if engine_override else None
    il_on = _footer_cfg.show_info_line if il is None else il

    # --- Display ---
    lines.append("<b>Display</b>")
    if show_cost_usage:
        lines.append(f"Cost & usage: <b>{cu_label}</b>")
    lines.append(f"Verbose: <b>{vb_display}</b>{_home_hint('vb', verbose_label)}")
    lines.append(f"Resume line: <b>{rl_label}</b>")
    lines.append(f"Info line: <b>{'on' if il_on else 'off'}</b>")
    lines.append("")

    # --- Routing ---
    lines.append("<b>Routing</b>")
    lines.append(f"Engine: <b>{engine_label}</b>")
    model_hint = _home_hint("md", model_label)
    if model_label == "default":
        engine_hint = _engine_model_hint(current_engine)
        model_hint = f"  · {engine_hint}"
    lines.append(f"Model: <b>{_shown_model(model_label)}</b>{model_hint}")
    lines.append(f"Listen: <b>{listen_label}</b>{_home_hint('tr', listen_label)}")
    # #981: agy steers through Untether's agy plugin (same predicate).
    followup_in_layout = current_engine == "claude" or (
        current_engine == "antigravity" and show_ask_questions
    )
    # App-server Codex can steer too, even before the chat has an override.
    codex_followup = current_engine == "codex" and _codex_transport(ctx) == "app-server"
    # #1721: a saved override can always be seen and cleared, whatever the engine.
    if followup_in_layout or codex_followup or followup_chat is not None:
        lines.append(
            f"Follow-up: <b>{followup_label}</b>{_home_hint('fu', followup_label)}"
        )
    # #294: master trigger pause indicator on the home page when there's a
    # trigger manager with configured crons/webhooks. Sits below the chat
    # "Listen" line to keep the two senses of "trigger" visually distinct
    # (cron/webhook system vs the renamed-from-trigger listen mode, #297).
    triggers_indicator: str | None = None
    triggers_paused = False
    triggers_has_any = False
    if ctx.trigger_manager is not None:
        triggers_paused = ctx.trigger_manager.is_paused
        triggers_has_any = (
            len(ctx.trigger_manager.cron_ids()) > 0
            or ctx.trigger_manager.webhook_count > 0
        )
        if triggers_has_any:
            state = "⏸ paused" if triggers_paused else "active"
            triggers_indicator = f"⏰ Triggers: <b>{state}</b>"
    if triggers_indicator is not None:
        lines.append(triggers_indicator)
    if show_reasoning:
        home_rs_label = get_reasoning_label(current_engine)
        if rs_ignored is not None:
            rs_hint = f"  · {rs_ignored} not supported"
        elif reasoning_label == "default":
            engine_default = get_engine_default_reasoning(current_engine)
            rs_hint = f"  · {engine_default}" if engine_default else ""
        else:
            rs_hint = _home_hint("rs", reasoning_label)
        # #1519: an OpenCode variant is free text.
        shown_rs = html.escape(reasoning_label, quote=False)
        lines.append(f"{home_rs_label}: <b>{shown_rs}</b>{rs_hint}")

    # #296 D3: the help-centre index, and the same bug template as About.
    lines.append("")
    lines.append(
        f'📖 <a href="{_HELP_BASE}">Help guides</a>'
        f' · 🐛 <a href="{_BUG_REPORT_URL}">Report a bug</a>'
    )

    buttons: list[list[dict[str, str]]] = []

    if current_engine == "claude":
        # Claude Code layout
        buttons.append(
            [
                {"text": "📋 Permission mode", "callback_data": "config:pm"},
                {"text": "❓ Ask mode", "callback_data": "config:aq"},
            ]
        )
        buttons.append(
            [
                {"text": "📝 Diff preview", "callback_data": "config:dp"},
                {"text": "🔍 Verbose", "callback_data": "config:vb"},
            ]
        )
        buttons.append(
            [
                {"text": "💰 Cost & usage", "callback_data": "config:cu"},
                {"text": "↩️ Resume line", "callback_data": "config:rl"},
            ]
        )
        buttons.append(
            [
                {"text": "📡 Listen", "callback_data": "config:tr"},
                {"text": "🔁 Loop mode", "callback_data": "config:loop"},
            ]
        )
        buttons.append(
            [
                {"text": f"🧠 {home_rs_label}", "callback_data": "config:rs"},
                {"text": "⚙️ Engine & model", "callback_data": "config:ag"},
            ]
        )
        buttons.append(
            [
                {"text": "↪️ Follow-up", "callback_data": "config:fu"},
                {"text": "ℹ️ About", "callback_data": "config:ab"},
            ]
        )
    elif current_engine == "codex":
        # Codex layout
        row1 = [{"text": "📋 Approval policy", "callback_data": "config:pm"}]
        if show_cost_usage:
            row1.append({"text": "💰 Cost & usage", "callback_data": "config:cu"})
        buttons.append(row1)
        app_row = []
        if show_ask_questions:
            # #965: Plan mode question buttons.
            app_row.append({"text": "❓ Questions", "callback_data": "config:aq"})
        if show_diff_preview:
            # #963: app-server approval cards.
            app_row.append({"text": "📝 Diff preview", "callback_data": "config:dp"})
        if app_row:
            buttons.append(app_row)
        buttons.append(
            [
                {"text": "🔍 Verbose", "callback_data": "config:vb"},
                {"text": "↩️ Resume line", "callback_data": "config:rl"},
            ]
        )
        buttons.append(
            [
                {"text": "📡 Listen", "callback_data": "config:tr"},
                {"text": "⚙️ Engine & model", "callback_data": "config:ag"},
            ]
        )
        buttons.append(
            [
                {"text": f"🧠 {home_rs_label}", "callback_data": "config:rs"},
                {"text": "ℹ️ About", "callback_data": "config:ab"},
            ]
        )
        if show_web_search:
            buttons.append([{"text": "🌐 Web search", "callback_data": "config:ws"}])
    elif current_engine == "gemini":
        # Gemini layout
        buttons.append(
            [
                {"text": "📋 Approval mode", "callback_data": "config:pm"},
                {"text": "💰 Cost & usage", "callback_data": "config:cu"},
            ]
        )
        buttons.append(
            [
                {"text": "🔍 Verbose", "callback_data": "config:vb"},
                {"text": "↩️ Resume line", "callback_data": "config:rl"},
            ]
        )
        buttons.append(
            [
                {"text": "📡 Listen", "callback_data": "config:tr"},
                {"text": "⚙️ Engine & model", "callback_data": "config:ag"},
            ]
        )
        buttons.append([{"text": "ℹ️ About", "callback_data": "config:ab"}])
    else:
        # Other engines
        row1 = []
        if show_plan_mode:
            # Antigravity (#558): the only non-Claude/Codex/Gemini engine
            # with a permission mode.
            row1.append({"text": "📋 Permission mode", "callback_data": "config:pm"})
        if show_cost_usage:
            row1.append({"text": "💰 Cost & usage", "callback_data": "config:cu"})
        row1.append({"text": "↩️ Resume line", "callback_data": "config:rl"})
        buttons.append(row1)
        buttons.append(
            [
                {"text": "🔍 Verbose", "callback_data": "config:vb"},
                {"text": "⚙️ Engine & model", "callback_data": "config:ag"},
            ]
        )
        row3 = [{"text": "📡 Listen", "callback_data": "config:tr"}]
        if show_reasoning:
            row3.append({"text": f"🧠 {home_rs_label}", "callback_data": "config:rs"})
        buttons.append(row3)
        if current_engine == "antigravity":
            # #980/#981: questions and steer need Untether's agy plugin; the
            # 🔐 page says whether it is installed and how (read-only).
            row4 = [{"text": "🔐 Telegram approvals", "callback_data": "config:gt"}]
            if show_ask_questions:
                row4.insert(0, {"text": "❓ Ask mode", "callback_data": "config:aq"})
                buttons.append(row4)
                # #1090: Diff preview needs the same plugin.
                buttons.append(
                    [
                        {"text": "📝 Diff preview", "callback_data": "config:dp"},
                        {"text": "↪️ Follow-up", "callback_data": "config:fu"},
                    ]
                )
                buttons.append([{"text": "ℹ️ About", "callback_data": "config:ab"}])
            else:
                row4.append({"text": "ℹ️ About", "callback_data": "config:ab"})
                buttons.append(row4)
        else:
            buttons.append([{"text": "ℹ️ About", "callback_data": "config:ab"}])

    buttons.append([{"text": "🏷 Info line", "callback_data": "config:il"}])

    if (codex_followup or followup_chat is not None) and not followup_in_layout:
        buttons.append([{"text": "↪️ Follow-up", "callback_data": "config:fu"}])

    # #296: a ⏰ Triggers navigation button whenever triggers are enabled
    # (even with none configured, D2 — the page explains how to add one),
    # next to #294's one-tap pause/resume toggle when any are configured.
    # No row when [triggers] is disabled (no manager).
    if ctx.trigger_manager is not None:
        tg_row = [{"text": "⏰ Triggers", "callback_data": "config:tg"}]
        if triggers_has_any:
            if triggers_paused:
                tg_row.append(
                    {"text": "▶️ Resume triggers", "callback_data": "config:tg:resume"}
                )
            else:
                tg_row.append(
                    {"text": "⏸ Pause triggers", "callback_data": "config:tg:pause"}
                )
        buttons.append(tg_row)

    await _respond(ctx, "\n".join(lines), buttons)


# ---------------------------------------------------------------------------
# Plan mode
# ---------------------------------------------------------------------------

# #741 `pa` is Untether's plan-gate sugar (CLI plan + auto-approved
# ExitPlanMode); `auto` is now Claude Code's own classifier-gated auto mode.
_PM_MODES: dict[str, str] = {
    "on": "plan",
    "pa": CLAUDE_PLAN_AUTO_MODE,
    "auto": "auto",
    "off": "acceptEdits",
}

_CODEX_PM_MODES: dict[str, str] = {
    "fa": "auto",
    "safe": "safe",
    # #421: app-server only (exec can't ask); the page offers them there.
    "ask": "ask",
    "aw": "ask-writes",
    "rev": "review",
    "plan": "plan",  # #965; plan-auto is a /planmode value only
}
_CODEX_EXEC_PM_ACTIONS = frozenset({"fa", "safe", "cxc"})
# Home-page label per stored Codex mode (None = Full auto); unknown → as
# each transport runs it (exec: full auto, app-server: safe, DEC-5).
_CODEX_PM_LABELS: dict[str, str] = {
    "safe": "safe",
    "ask": "ask me",
    "ask-writes": "ask before writes",
    "review": "auto-review",
    "plan": "plan first",
    "plan-auto": "plan first (auto)",
}


# #965: Codex's Ask mode toggle (app-server).
_CODEX_ASK_LABEL = "Questions"

# #421: Codex tier labels share "ask me" with Antigravity, whose hint is wrong here.
_CODEX_HOME_HINTS: dict[str, str] = {
    "ask me": "asks before network or outside files",
    "ask before writes": "asks before every write",
    "auto-review": "Codex's reviewer decides",
    "plan first": "plans before acting",
    "plan first (auto)": "plans, then goes ahead",
}


def _codex_transport(ctx: CommandContext) -> str:
    """``exec`` or ``app-server``: the Codex runner's ``transport`` (#421)."""
    try:
        runner = ctx.runtime.resolve_runner(
            resume_token=None, engine_override="codex"
        ).runner
    except Exception:  # noqa: BLE001 — a label must never break /config
        return "exec"
    transport = getattr(runner, "transport", "exec")
    return transport if transport == "app-server" else "exec"


def _codex_pm_label(pm: str | None, transport: str) -> str:
    if pm is None or pm == "auto":
        return "full auto"
    label = _CODEX_PM_LABELS.get(pm)
    if label is None:
        return "safe" if transport == "app-server" else "full auto"
    if transport != "app-server" and pm != "safe":
        return f"{label} (needs app-server)"  # exec refuses it before spawn
    return label


def _codex_app_server_pm_page(
    current_label: str,
) -> tuple[list[str], list[list[dict[str, str]]]]:
    """#421: the app-server tiers (plan §5.6 wording), plus Plan first (#965)."""
    lines = [
        "<b>📋 Approval policy</b>",
        "",
        "Codex asks when an action needs more than its sandbox allows, not"
        " before every tool like Claude.",
        "",
        "• <b>Full auto</b> — no prompts; uses your Codex sandbox setting (default)",
        "• <b>Safe</b> — read-only, no prompts; tests, builds and installs fail",
        "• <b>Ask me</b> — edits files in this project on its own; asks you"
        " here before network access, files outside the project or commands"
        " its rules flag. <i>Read-only in projects Codex doesn't trust yet.</i>",
        "• <b>Ask before writes</b> — read-only; asks you before every file"
        " change and every command that needs more",
        "• <b>Auto-review</b> — like Ask me, but Codex's reviewer decides"
        " instead of you (extra Codex usage)",
        "• <b>Plan first</b> — Codex plans without changing anything (asks"
        " before anything more than reading); tap Approve on the plan card"
        " to go ahead",
        "",
        "Cron and webhook runs never ask: actions that need approval fail.",
        "",
        f"Current: <b>{current_label}</b>",
        "",
        _learn_more("interactive-approval", "codex-cli--approval-policy"),
    ]

    def button(text: str, action: str, label: str) -> dict[str, str]:
        return {
            "text": _check(text, active=current_label == label),
            "callback_data": f"config:pm:{action}",
        }

    buttons = [
        [button("Full auto", "fa", "full auto"), button("Safe", "safe", "safe")],
        [
            button("Ask me", "ask", "ask me"),
            button("Ask before writes", "aw", "ask before writes"),
        ],
        [
            button("Auto-review", "rev", "auto-review"),
            button("Plan first", "plan", "plan first"),
        ],
        [
            {"text": "Clear override", "callback_data": "config:pm:cxc"},
            {"text": "← Back", "callback_data": "config:home"},
        ],
    ]
    return lines, buttons


_GEMINI_AM_MODES: dict[str, str] = {"ya": "yolo", "ae": "auto_edit"}


async def _page_planmode(ctx: CommandContext, action: str | None = None) -> None:
    from ..chat_prefs import shared_prefs_store
    from ..engine_overrides import (
        PERMISSION_MODE_SUPPORTED_ENGINES,
        with_override,
    )

    config_path = ctx.config_path
    if config_path is None:
        await _respond(
            ctx,
            f"<b>📋 Permission mode</b>\n\nUnavailable {NO_CONFIG_PATH}",
            [[{"text": "← Back", "callback_data": "config:home"}]],
        )
        return

    prefs = shared_prefs_store(config_path)
    chat_id = ctx.message.channel_id

    current_engine, _ = await _resolve_effective_engine(ctx)
    if current_engine not in PERMISSION_MODE_SUPPORTED_ENGINES:
        if action is not None:
            _set_late_toast(ctx, _STALE_TOAST)
        await _respond(
            ctx,
            (
                "<b>📋 Permission mode</b>\n\n"
                "Only available for Claude Code, Codex, Antigravity CLI and"
                " Gemini CLI."
            ),
            [[{"text": "← Back", "callback_data": "config:home"}]],
        )
        return

    engine = current_engine
    codex_transport = _codex_transport(ctx) if engine == "codex" else None
    if action is not None and ctx.callback_query_id is not None:
        # #1281: a tap from a page left open for another engine (the chat
        # switched since) changes nothing; a typed `pm:clr` still clears.
        if _pm_page_offers(engine, action, transport=codex_transport):
            _set_late_toast(ctx, _TOAST_LABELS["pm"][action])
        else:
            # #1473: leave the stale page as it is. Redrawing it as the
            # current engine's page put that engine's buttons where the old
            # ones were, so the next tap on "the same page" changed it.
            _set_late_toast(ctx, _STALE_TOAST)
            return

    # --- Codex approval policy actions ---
    if engine == "codex" and action in _CODEX_PM_MODES:
        current = await prefs.get_engine_override(chat_id, engine)
        mode_value = _CODEX_PM_MODES[action]
        updated = with_override(
            current, permission_mode=mode_value if mode_value != "auto" else None
        )
        await prefs.set_engine_override(chat_id, engine, updated, sets_mode=True)
        logger.info(
            "config.approval_policy.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            mode=action,
        )
        await _page_home(ctx)
        return

    # --- Antigravity permission mode actions (#558, D21) ---
    if engine == "antigravity" and action in agy_mode.ANTIGRAVITY_PM_ACTIONS:
        mode_value = agy_mode.ANTIGRAVITY_PM_ACTIONS[action]
        # Ask me is stored even when the host has no Telegram approvals yet
        # (a typed `/config pm:aga`): the run is then refused with the
        # install hint, never run as something else (#980).
        current = await prefs.get_engine_override(chat_id, engine)
        updated = with_override(current, permission_mode=mode_value)
        await prefs.set_engine_override(chat_id, engine, updated, sets_mode=True)
        logger.info(
            "config.antigravity_permission_mode.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            mode=action,
        )
        await _page_home(ctx)
        return

    # --- Claude plan mode actions ---
    if engine == "claude" and action in _PM_MODES:
        current = await prefs.get_engine_override(chat_id, engine)
        updated = with_override(current, permission_mode=_PM_MODES[action])
        await prefs.set_engine_override(chat_id, engine, updated, sets_mode=True)
        logger.info(
            "config.planmode.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            mode=action,
        )
        await _page_home(ctx)
        return

    # --- Gemini approval mode actions ---
    if engine == "gemini" and action in _GEMINI_AM_MODES:
        current = await prefs.get_engine_override(chat_id, engine)
        updated = with_override(current, permission_mode=_GEMINI_AM_MODES[action])
        await prefs.set_engine_override(chat_id, engine, updated, sets_mode=True)
        logger.info(
            "config.approval_mode.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            mode=action,
        )
        await _page_home(ctx)
        return

    if engine == "gemini" and action == "ro":
        current = await prefs.get_engine_override(chat_id, engine)
        updated = with_override(current, permission_mode=None)
        await prefs.set_engine_override(chat_id, engine, updated, sets_mode=True)
        logger.info(
            "config.approval_mode.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            mode="ro",
        )
        await _page_home(ctx)
        return

    # --- Clear (all engines; ``agc`` / ``cxc`` are the agy / Codex pages'
    # own, so their toasts name the page: #1060, #1155) ---
    if (
        action == "clr"
        or (engine == "antigravity" and action == "agc")
        or (engine == "codex" and action == "cxc")
    ):
        current = await prefs.get_engine_override(chat_id, engine)
        updated = with_override(current, permission_mode=None)
        await prefs.set_engine_override(chat_id, engine, updated, sets_mode=True)
        logger.info(
            "config.permission_mode.cleared",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            engine=engine,
        )
        await _page_home(ctx)
        return

    # --- Display page ---
    override = await prefs.get_engine_override(chat_id, engine)
    pm = override.permission_mode if override else None

    if engine == "claude":
        current_label = NO_OVERRIDE_LABEL if pm is None else mode_display(pm)[0]

        # #747: bullets come from the shared table, in button order.
        bullets = [
            f"• <b>{CLAUDE_MODE_TEXT[stored].ui_name}</b>{cli_name_suffix(stored)}"
            f" — {CLAUDE_MODE_TEXT[stored].summary}"
            for stored in BUTTON_MODES
        ]
        lines = [
            "<b>📋 Permission mode</b>",
            "",
            "How much Claude checks with you before acting.",
            "",
            *bullets,
            "",
            f"ℹ️ <i>Clear override → {NO_OVERRIDE_LABEL}: {NO_OVERRIDE_TEXT}</i>",
            f"ℹ️ <i>Changes apply from your next message. {APPLY_TIMING_TEXT}</i>",
            "",
            f"Current: <b>{current_label}</b>",
            "",
            _learn_more("plan-mode"),
        ]

        buttons = [
            [
                {
                    "text": _check("Off", active=current_label == "off"),
                    "callback_data": "config:pm:off",
                },
                {
                    "text": _check("On", active=current_label == "on"),
                    "callback_data": "config:pm:on",
                },
            ],
            [
                {
                    "text": _check("Plan-auto", active=current_label == "plan-auto"),
                    "callback_data": "config:pm:pa",
                },
                {
                    "text": _check("Auto", active=current_label == "auto"),
                    "callback_data": "config:pm:auto",
                },
            ],
            [
                {"text": "Clear override", "callback_data": "config:pm:clr"},
            ],
            [{"text": "← Back", "callback_data": "config:home"}],
        ]

    elif engine == "codex" and codex_transport == "app-server":
        lines, buttons = _codex_app_server_pm_page(_codex_pm_label(pm, "app-server"))

    elif engine == "codex":
        current_label = _codex_pm_label(pm, "exec")

        lines = [
            "<b>📋 Approval policy</b>",
            "",
            "Codex runs unattended — it never stops to ask."
            " This picks its sandbox before the run.",
            "",
            "• <b>full auto</b> — uses your Codex sandbox setting; for a trusted"
            " project that usually means it can edit files there (default)",
            "• <b>safe</b> — read-only: Codex can read files and run read-only"
            " commands; edits, writes and network access are blocked — including"
            " caches and /tmp, so tests, builds and installs will fail",
            "",
            f"Current: <b>{current_label}</b>",
            "",
            _learn_more("interactive-approval", "codex-cli--approval-policy"),
        ]

        buttons = [
            [
                {
                    "text": _check("Full auto", active=current_label == "full auto"),
                    "callback_data": "config:pm:fa",
                },
                {
                    "text": _check("Safe", active=current_label == "safe"),
                    "callback_data": "config:pm:safe",
                },
            ],
            [
                # #1155: the page's own clear, so the toast says
                # "Approval policy" (``clr`` still clears when typed).
                {"text": "Clear override", "callback_data": "config:pm:cxc"},
                {"text": "← Back", "callback_data": "config:home"},
            ],
        ]

    elif engine == "antigravity":
        agy_value, agy_source = await agy_mode.antigravity_effective_mode(
            prefs, chat_id, ctx.runtime
        )
        current_label = agy_mode.antigravity_mode_label(agy_value)
        active_mode = agy_mode.canonical_mode(agy_value)
        lines = [
            "<b>📋 Permission mode</b>",
            "",
            # #1080: Ask me does stop to ask, so not "it can't ask you".
            "This picks what Antigravity may do on its own, and in Ask me"
            " what it asks you about first in Telegram.",
            "",
            "• <b>Workspace</b> — edits files in this project (and temp"
            " folders); it has no shell, web or MCP tools. Not a"
            " sandbox: a run can still write files that later runs or tools"
            " execute (default)",
            "• <b>Ask me</b> — reads and edits files in this project on its"
            " own, and asks you in Telegram (with the command or a diff)"
            " before shell commands, web, MCP, subagents and files outside"
            " the project. A Deny, or no answer in 15 min, blocks the tool."
            " Needs Telegram approvals on the host (🔐 below). Cron and"
            " webhook runs only get it when the cron itself sets it",
            "• <b>Plan first</b> — writes a plan and changes nothing; the plan"
            " is posted with Approve / Deny / Let's discuss, and Approve"
            " carries it out in Workspace mode. Scheduled runs only post"
            " the plan",
            "• <b>Full access</b> — every tool is approved, including shell,"
            " network and files outside the project (agy's"
            " --dangerously-skip-permissions). Cron and webhook runs only get"
            " this when the cron itself sets it",
            "",
            "⚠️ <b>After switching between Workspace / Plan first and Ask me"
            " / Full access, send /new.</b> A conversation keeps the tools it"
            " started with: one that started in Workspace or Plan first has"
            " no shell (so Ask me would have nothing to ask about), and one"
            " that started in Ask me or Full access keeps reaching for it,"
            " which Workspace and Plan first then block. The new mode applies"
            " from the next new conversation. Switching within a pair"
            " (Workspace ↔ Plan first, Ask me ↔ Full access) applies from"
            " your next message.",
            "",
            f"Current: <b>{current_label}</b>{agy_mode.source_suffix(agy_source)}",
            "",
            _learn_more("interactive-approval", "antigravity-cli--permission-mode"),
        ]
        from ...antigravity import gate_plugin

        # #980: no Telegram approvals on the host → "🔒 Ask me — set up",
        # which opens their status page (install is a host command).
        gate_ready = await anyio.to_thread.run_sync(gate_plugin.installed_ready)
        buttons = [
            [
                {
                    "text": _check(
                        agy_mode.button_text(action_id, gate_ready=gate_ready),
                        active=active_mode
                        == agy_mode.ANTIGRAVITY_PM_ACTIONS[action_id],
                    ),
                    "callback_data": (
                        "config:gt"
                        if action_id == "aga" and not gate_ready
                        else f"config:pm:{action_id}"
                    ),
                }
                for action_id in row
            ]
            for row in agy_mode.BUTTON_ROWS
        ]
        buttons.append(
            [{"text": "🔐 Telegram approvals", "callback_data": "config:gt"}]
        )
        buttons.append(
            [
                {
                    "text": "Clear override",
                    "callback_data": "config:pm:agc",
                },
                {"text": "← Back", "callback_data": "config:home"},
            ]
        )

    elif engine == "gemini":
        if pm == "yolo":
            current_label = "full access"
        elif pm == "auto_edit":
            current_label = "edit files"
        else:
            current_label = "read-only"

        lines = [
            "<b>📋 Approval mode</b>",
            "",
            "Control which tools Gemini can use in non-interactive mode.",
            "",
            "• <b>read-only</b> — research only, no modifications (default)",
            "• <b>edit files</b> — file reads/writes OK, shell commands blocked",
            "• <b>full access</b> — all tools approved",
            "",
            f"Current: <b>{current_label}</b>",
            "",
            _learn_more("interactive-approval", "gemini-cli--approval-mode"),
        ]

        buttons = [
            [
                {
                    "text": _check("Read-only", active=pm not in {"yolo", "auto_edit"}),
                    "callback_data": "config:pm:ro",
                },
                {
                    "text": _check("Edit files", active=pm == "auto_edit"),
                    "callback_data": "config:pm:ae",
                },
            ],
            [
                {
                    "text": _check("Full access", active=pm == "yolo"),
                    "callback_data": "config:pm:ya",
                },
                {"text": "Clear override", "callback_data": "config:pm:clr"},
            ],
            [{"text": "← Back", "callback_data": "config:home"}],
        ]

    await _respond(ctx, "\n".join(lines), buttons)


# ---------------------------------------------------------------------------
# Loop mode (#289)
# ---------------------------------------------------------------------------


async def _page_loop(ctx: CommandContext, action: str | None = None) -> None:
    """Loop mode toggle for /loop and ScheduleWakeup observation (#289).

    Mirrors the shape of ``_page_planmode``: tri-state per-chat override
    (on / off / clear → fall back to global ``[loop] enabled``), explicit
    cost/quota warning before enabling, deeplink to ``/config:cu`` for
    setting a budget cap.
    """
    from ..chat_prefs import shared_prefs_store
    from ..engine_overrides import LOOP_SUPPORTED_ENGINES, with_override

    config_path = ctx.config_path
    if config_path is None:
        await _respond(
            ctx,
            f"<b>🔁 Loop mode</b>\n\nUnavailable {NO_CONFIG_PATH}",
            [[{"text": "← Back", "callback_data": "config:home"}]],
        )
        return

    prefs = shared_prefs_store(config_path)
    chat_id = ctx.message.channel_id

    current_engine, _ = await _resolve_effective_engine(ctx)
    if current_engine not in LOOP_SUPPORTED_ENGINES:
        await _respond(
            ctx,
            (
                "<b>🔁 Loop mode</b>\n\nOnly available for Claude Code — "
                "other engines don't have <code>/loop</code> or "
                "<code>ScheduleWakeup</code>."
            ),
            [[{"text": "← Back", "callback_data": "config:home"}]],
        )
        return

    engine = current_engine

    # Action handlers
    if action in {"on", "off", "clr"}:
        current = await prefs.get_engine_override(chat_id, engine)
        if action == "on":
            new_value: bool | None = True
        elif action == "off":
            new_value = False
        else:
            new_value = None
        updated = with_override(current, loop_enabled=new_value)
        await prefs.set_engine_override(chat_id, engine, updated)
        logger.info(
            "config.loop.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            value=new_value,
        )
        await _page_home(ctx)
        return

    # Render — resolve current effective state
    current = await prefs.get_engine_override(chat_id, engine)
    per_chat = current.loop_enabled if current else None
    if per_chat is None:
        try:
            from ...settings import load_settings_if_exists

            result = load_settings_if_exists()
            global_enabled = (
                bool(result[0].loop.enabled) if result is not None else False
            )
        except Exception:  # noqa: BLE001
            global_enabled = False
        effective = "On (global)" if global_enabled else "Off (global)"
    elif per_chat:
        effective = "On (per-chat)"
    else:
        effective = "Off (per-chat)"

    body = (
        f"<b>🔁 Loop mode</b>\n\n"
        f"Currently: <b>{effective}</b>\n\n"
        f"When <b>ON</b>:\n"
        f"  Claude Code can schedule and continue tasks autonomously.\n"
        f"  <code>/loop 5m check the deploy</code> works end-to-end via "
        f"Telegram — Untether observes Claude's CronCreate / "
        f"ScheduleWakeup tool calls and re-fires each iteration when due, "
        f"spawning a fresh <code>claude --resume</code> per fire.\n\n"
        f"When <b>OFF</b> (default):\n"
        f"  Claude Code only runs when you message it. <code>/loop</code> "
        f"appears to register schedules during a turn, but nothing fires "
        f"after the subprocess exits.\n\n"
        f"⚠️ <b>Cost &amp; quota risk when ON</b>\n"
        f"  Autonomous loops consume API credits or your Claude "
        f"subscription quota. A 24h <code>/loop 1m</code> can fire up to "
        f"1440 times. Set a budget in 💰 Cost &amp; usage <i>before</i> "
        f"turning Loop mode on — the same daily cost cap applies to loop "
        f"fires automatically.\n\n"
        f"{_learn_more('schedule-tasks', 'loop-mode')}"
    )
    buttons = [
        [
            {
                "text": _check("On", active=per_chat is True),
                "callback_data": "config:loop:on",
            },
            {
                "text": _check("Off", active=per_chat is False),
                "callback_data": "config:loop:off",
            },
        ],
        [
            {"text": "Clear override", "callback_data": "config:loop:clr"},
            {"text": "💰 Set a budget", "callback_data": "config:cu"},
        ],
        [{"text": "← Back", "callback_data": "config:home"}],
    ]
    await _respond(ctx, body, buttons)


# ---------------------------------------------------------------------------
# Verbose
# ---------------------------------------------------------------------------


async def _page_verbose(ctx: CommandContext, action: str | None = None) -> None:
    from .verbose import _VERBOSE_OVERRIDES, get_verbosity_override

    chat_id = ctx.message.channel_id

    if action == "on":
        _VERBOSE_OVERRIDES[chat_id] = "verbose"
        logger.info(
            "config.verbose.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            verbosity="verbose",
        )
        await _page_home(ctx)
        return
    elif action == "off":
        _VERBOSE_OVERRIDES[chat_id] = "compact"
        logger.info(
            "config.verbose.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            verbosity="compact",
        )
        await _page_home(ctx)
        return
    elif action == "clr":
        _VERBOSE_OVERRIDES.pop(chat_id, None)
        logger.info(
            "config.verbose.cleared", chat_id=chat_id, sender_id=ctx.message.sender_id
        )
        await _page_home(ctx)
        return

    current = get_verbosity_override(chat_id)
    if current == "verbose":
        current_label = "on"
    elif current == "compact":
        current_label = "off"
    else:
        current_label = "off"

    lines = [
        "<b>🔍 Verbose progress</b>",
        "",
        "Choose how much detail to show while the agent is working.",
        "",
        "• <b>on</b> — show file paths, commands, and search patterns",
        "• <b>off</b> — show action names only (default)",
        "",
        f"Current: <b>{current_label}</b>",
        "",
        _learn_more("verbose-progress"),
    ]

    is_on = current == "verbose"
    buttons = [
        _toggle_row(
            "Verbose",
            current=True if is_on else (False if current == "compact" else None),
            default=False,
            on_data="config:vb:on",
            off_data="config:vb:off",
            clr_data="config:vb:clr",
        ),
        [{"text": "← Back", "callback_data": "config:home"}],
    ]

    await _respond(ctx, "\n".join(lines), buttons)


# ---------------------------------------------------------------------------
# Default engine
# ---------------------------------------------------------------------------


async def _page_engine(ctx: CommandContext, action: str | None = None) -> None:
    from ..chat_prefs import shared_prefs_store
    from ..engine_overrides import with_override

    config_path = ctx.config_path
    if config_path is None:
        await _respond(
            ctx,
            f"<b>⚙️ Engine & model</b>\n\nUnavailable {NO_CONFIG_PATH}",
            [[{"text": "← Back", "callback_data": "config:home"}]],
        )
        return

    prefs = shared_prefs_store(config_path)
    chat_id = ctx.message.channel_id
    # #1165: offer only engines that can run (the startup message's list).
    available = list(ctx.runtime.available_engine_ids())

    if action is not None:
        # #1281: an engine button for one that can't run here changes nothing.
        _set_late_toast(
            ctx,
            _TOAST_LABELS["ag"].get(action)
            or (f"Engine: {action}" if action in available else _STALE_TOAST),
        )

    if action == "md_clr":
        # Clear model override (handled here for the merged page)
        current_engine, _ = await _resolve_effective_engine(ctx)
        current = await prefs.get_engine_override(chat_id, current_engine)
        if current and current.model:
            updated = with_override(current, model=None)
            await prefs.set_engine_override(chat_id, current_engine, updated)
            logger.info(
                "config.model.cleared", chat_id=chat_id, sender_id=ctx.message.sender_id
            )
        await _page_engine(ctx)
        return

    if action == "clr":
        await prefs.clear_default_engine(chat_id)
        logger.info(
            "config.engine.cleared", chat_id=chat_id, sender_id=ctx.message.sender_id
        )
        await _page_home(ctx)
        return
    elif action and action in available:
        await prefs.set_default_engine(chat_id, action)
        logger.info(
            "config.engine.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            engine=action,
        )
        await _page_home(ctx)
        return

    current = await prefs.get_default_engine(chat_id)
    current_engine, effective_label = await _resolve_effective_engine(ctx)

    # Model info
    engine_override = await prefs.get_engine_override(chat_id, current_engine)
    model_override = engine_override.model if engine_override else None
    engine_hint = _engine_model_hint(current_engine)
    model_label = (
        _shown_model(model_override) if model_override else f"default ({engine_hint})"
    )

    has_picker = current_engine == "opencode" and current_engine in available  # #512

    lines = [
        "<b>⚙️ Engine & model</b>",
        "",
        "Choose which coding agent runs your tasks in this chat.",
        "The global default is used unless you override it here.",
        "",
        f"Engine: <b>{effective_label}</b>",
        f"Model: <b>{model_label}</b>",
        "",
        ("Tap <b>Choose model</b>, or use" if has_picker else "Use")
        + " <code>/model set &lt;name&gt;</code> to choose a model.",
    ]

    if any(eid in DEPRECATED_ENGINES for eid in available):
        deprecated_shown = ", ".join(
            eid for eid in available if eid in DEPRECATED_ENGINES
        )
        lines += [
            "",
            f"⚠️ <b>{deprecated_shown}</b> — deprecated, no longer supported,"
            " may be removed in a future release. Prefer another engine.",
        ]

    unavailable_notes = ctx.runtime.engine_availability_notes()
    if unavailable_notes:
        lines += ["", f"<i>{html.escape('; '.join(unavailable_notes))}</i>"]

    lines += [
        "",
        f'📖 <a href="{_help_url("switch-engines")}">Engines</a>'
        f' · <a href="{_help_url("model-reasoning")}">Models</a>',
    ]

    engine_buttons = [
        {
            "text": _check(
                f"{eid} ⚠️" if eid in DEPRECATED_ENGINES else eid,
                active=current == eid,
            ),
            "callback_data": f"config:ag:{eid}",
        }
        for eid in available
    ]

    buttons: list[list[dict[str, str]]] = [
        engine_buttons[i : i + 2] for i in range(0, len(engine_buttons), 2)
    ]

    if has_picker:
        buttons.append([{"text": "Choose model", "callback_data": "config:md:v0"}])
    buttons.append(
        [
            {"text": "Clear engine", "callback_data": "config:ag:clr"},
            {"text": "Clear model", "callback_data": "config:ag:md_clr"},
        ]
    )
    buttons.append([{"text": "← Back", "callback_data": "config:home"}])

    await _respond(ctx, "\n".join(lines), buttons)


# ---------------------------------------------------------------------------
# Listen mode (#297: renamed from "Trigger mode" to disambiguate from
# webhook/cron triggers. Callback prefix `tr` kept for stable callback_data.)
# ---------------------------------------------------------------------------


async def _page_trigger(ctx: CommandContext, action: str | None = None) -> None:
    from ..chat_prefs import shared_prefs_store

    config_path = ctx.config_path
    if config_path is None:
        await _respond(
            ctx,
            f"<b>📡 Listen mode</b>\n\nUnavailable {NO_CONFIG_PATH}",
            [[{"text": "← Back", "callback_data": "config:home"}]],
        )
        return

    prefs = shared_prefs_store(config_path)
    chat_id = ctx.message.channel_id

    if action == "all":
        await prefs.clear_listen_mode(chat_id)
        logger.info(
            "config.listen.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            mode="all",
        )
        await _page_home(ctx)
        return
    elif action == "men":
        await prefs.set_listen_mode(chat_id, "mentions")
        logger.info(
            "config.listen.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            mode="mentions",
        )
        await _page_home(ctx)
        return
    elif action == "clr":
        await prefs.clear_listen_mode(chat_id)
        logger.info(
            "config.listen.cleared", chat_id=chat_id, sender_id=ctx.message.sender_id
        )
        await _page_home(ctx)
        return

    current = await prefs.get_listen_mode(chat_id)
    current_label = current or "all"

    lines = [
        "<b>📡 Listen mode</b>",
        "",
        "Control when the bot responds in group chats.",
        "",
        "• <b>all</b> — respond to every message (default)",
        "• <b>mentions</b> — only respond when @mentioned",
        "",
        f"Current: <b>{current_label}</b>",
        "",
        _learn_more("group-chat", "set-listen-mode-for-groups"),
    ]

    buttons = [
        [
            {
                "text": _check("All", active=current_label == "all"),
                "callback_data": "config:tr:all",
            },
            {
                "text": _check("Mentions", active=current_label == "mentions"),
                "callback_data": "config:tr:men",
            },
        ],
        [
            {"text": "Clear override", "callback_data": "config:tr:clr"},
            {"text": "← Back", "callback_data": "config:home"},
        ],
    ]

    await _respond(ctx, "\n".join(lines), buttons)


# ---------------------------------------------------------------------------
# Follow-up mode (#775): queue vs steer for messages sent during a live run
# ---------------------------------------------------------------------------


def _followup_default() -> str:
    """The ``[transports.telegram] followup_mode`` default (``queue``)."""
    try:
        from ...settings import load_settings_if_exists

        result = load_settings_if_exists()
        if result is not None:
            return result[0].transports.telegram.followup_mode
    except (OSError, ValueError, KeyError, AttributeError):
        pass
    return "queue"


async def _page_followup(ctx: CommandContext, action: str | None = None) -> None:
    from ...live_sessions import steer_backend
    from ..chat_prefs import shared_prefs_store

    config_path = ctx.config_path
    if config_path is None:
        await _respond(
            ctx,
            f"<b>↪️ Follow-up mode</b>\n\nUnavailable {NO_CONFIG_PATH}",
            [[{"text": "← Back", "callback_data": "config:home"}]],
        )
        return

    prefs = shared_prefs_store(config_path)
    chat_id = ctx.message.channel_id

    if action in {"q", "s"}:
        mode = "steer" if action == "s" else "queue"
        await prefs.set_followup_mode(chat_id, mode)
        logger.info(
            "config.followup.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            mode=mode,
        )
        await _page_home(ctx)
        return
    if action == "clr":
        await prefs.clear_followup_mode(chat_id)
        logger.info(
            "config.followup.cleared", chat_id=chat_id, sender_id=ctx.message.sender_id
        )
        await _page_home(ctx)
        return

    current = await prefs.get_followup_mode(chat_id)
    default = _followup_default()
    effective = current or default
    source = "chat" if current is not None else "default"
    current_engine, _label = await _resolve_effective_engine(ctx)
    # #1077: name the chat's engine, not Claude, in an Antigravity chat.
    who = {"claude": "Claude", "antigravity": "Antigravity"}.get(
        current_engine, "the agent"
    )

    lines = [
        "<b>↪️ Follow-up mode</b>",
        "",
        f"What a message sent while {who} is working does.",
        "",
        "• <b>queue</b> — waits for the current turn to finish, then runs (default)",
        f"• <b>steer</b> — goes straight into the running turn; {who} picks it "
        "up at its next step",
        "",
        "One-off: <code>/steer &lt;text&gt;</code> or "
        "<code>/queue &lt;text&gt;</code>. Files, albums and forwards always "
        "queue.",
        "",
        f"Current: <b>{effective}</b> ({source})",
    ]
    if current_engine == "antigravity":
        from ..engine_overrides import ask_questions_supported

        # #981: agy takes a steer before its next model call, through
        # Untether's agy plugin.
        lines += [
            "",
            "Antigravity: a steer reaches agy before its next step"
            + (
                "."
                if ask_questions_supported(current_engine)
                else " once Untether's agy plugin is installed on the host"
                " (<code>untether agy-gate install</code>); until then"
                " follow-ups queue."
            ),
        ]
    elif (backend := steer_backend(current_engine)) is None or not (
        backend.supports_steer
    ):
        lines += [
            "",
            "⚠️ Steer works on Claude Code, Codex (app-server) and Antigravity"
            f" only — <b>{current_engine}</b> runs here always queue follow-ups.",
        ]
    lines += ["", _learn_more("steer-follow-ups")]

    buttons = [
        [
            {
                "text": _check("Queue", active=effective == "queue"),
                "callback_data": "config:fu:q",
            },
            {
                "text": _check("Steer", active=effective == "steer"),
                "callback_data": "config:fu:s",
            },
        ],
        [
            {"text": "Clear override", "callback_data": "config:fu:clr"},
            {"text": "← Back", "callback_data": "config:home"},
        ],
    ]

    await _respond(ctx, "\n".join(lines), buttons)


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------


# #512: the picker's callback data, after ``config:md:``. A view only shows a
# page: ``v<page>`` (providers) or ``v<provider>.<page>`` (its models). A pick
# is ``s<list fingerprint>.<index>``: an index alone could name another model
# once the list changed.
_MD_VIEW_RE = re.compile(r"v([0-9]{1,4})(?:\.([0-9]{1,4}))?")
_MD_PICK_RE = re.compile(r"s([0-9a-f]{8})\.([0-9]{1,5})")
_MD_PROVIDERS_PER_PAGE = 20
_MD_MODELS_PER_PAGE = 10


async def _page_model(ctx: CommandContext, action: str | None = None) -> None:
    """OpenCode's model picker (#512). Anything else shows the merged engine &
    model page (old ``config:md`` buttons); ``clr`` is still handled here."""
    from ..chat_prefs import shared_prefs_store
    from ..engine_overrides import with_override

    if action == "clr":
        _set_late_toast(ctx, _TOAST_LABELS["md"][action])
        config_path = ctx.config_path
        if config_path is not None:
            prefs = shared_prefs_store(config_path)
            chat_id = ctx.message.channel_id
            current_engine, _ = await _resolve_effective_engine(ctx)
            current = await prefs.get_engine_override(chat_id, current_engine)
            updated = with_override(current, model=None)
            await prefs.set_engine_override(chat_id, current_engine, updated)
            logger.info(
                "config.model.cleared",
                chat_id=chat_id,
                sender_id=ctx.message.sender_id,
                engine=current_engine,
            )
        await _page_engine(ctx)
        return

    if pick := _MD_PICK_RE.fullmatch(action or ""):
        await _pick_opencode_model(ctx, pick[1], int(pick[2]))
        return
    view = _MD_VIEW_RE.fullmatch(action or "")
    if view is not None or action == "re":
        await _page_opencode_models(ctx, view)
        return
    if action is not None:
        _set_late_toast(ctx, _STALE_TOAST)

    # For navigation, redirect to the merged engine & model page
    await _page_engine(ctx)


async def _opencode_here(ctx: CommandContext) -> tuple[Any, Any] | None:
    """``(runner, folder)`` when a plain message in this chat runs OpenCode."""
    from ...runners.opencode import OpenCodeRunner

    engine, _ = await _resolve_effective_engine(ctx)
    if engine != "opencode" or ctx.config_path is None:
        return None
    try:
        runner = ctx.runtime.resolve_runner(
            resume_token=None, engine_override=engine
        ).runner
    except Exception:  # noqa: BLE001 — e.g. not installed: no picker
        return None
    if not isinstance(runner, OpenCodeRunner):
        return None
    return runner, await anyio.to_thread.run_sync(_chat_project_cwd, ctx)


async def _pick_opencode_model(
    ctx: CommandContext, fingerprint: str, index: int
) -> None:
    from ...runners.opencode import picked_opencode_model
    from ..chat_prefs import shared_prefs_store
    from ..engine_overrides import with_override

    here = await _opencode_here(ctx)
    model = picked_opencode_model(*here, fingerprint, index) if here else None
    if model is None or ctx.config_path is None:
        # Another engine now, a restart, or the list expired or changed: refuse
        # rather than guess, and leave the page alone (as in #1473).
        _set_late_toast(ctx, _STALE_TOAST)
        return
    prefs = shared_prefs_store(ctx.config_path)
    chat_id = ctx.message.channel_id
    current = await prefs.get_engine_override(chat_id, "opencode")
    updated = with_override(current, model=model)
    await prefs.set_engine_override(chat_id, "opencode", updated)
    logger.info(
        "config.model.set",
        chat_id=chat_id,
        sender_id=ctx.message.sender_id,
        engine="opencode",
        model=model,
    )
    _set_late_toast(ctx, f"Model: {model}"[:200])  # Telegram's toast limit
    await _page_engine(ctx)


async def _page_opencode_models(
    ctx: CommandContext, view: re.Match[str] | None
) -> None:
    """The providers, or one provider's models. *view* None: Refresh."""
    from ...runners.opencode import peek_opencode_models, read_opencode_models
    from ..chat_prefs import shared_prefs_store
    from ..engine_overrides import get_engine_default_model

    here = await _opencode_here(ctx)
    if here is None or ctx.config_path is None:
        await _page_engine(ctx)
        return
    runner, cwd = here
    title = "<b>⚙️ OpenCode models</b>"
    back = {"text": "← Back", "callback_data": "config:ag"}
    refresh = {"text": "↻ Refresh", "callback_data": "config:md:re"}
    if _is_callback(ctx) and (view is None or not peek_opencode_models(runner, cwd)):
        # No Back button here: the list would replace the page it opened.
        await _respond(ctx, f"{title}\n\nAsking OpenCode for its models…", [])
    models = await read_opencode_models(runner, cwd, refresh=view is None)
    if models is None:
        await _respond(
            ctx,
            f"{title}\n\nOpenCode didn't return a model list.\n\n"
            "Use <code>/model set &lt;name&gt;</code> to choose a model.",
            [[refresh, back]],
        )
        return

    prefs = shared_prefs_store(ctx.config_path)
    override = await prefs.get_engine_override(ctx.message.channel_id, "opencode")
    active = (
        (override.model if override else None)
        or runner.model
        or get_engine_default_model("opencode")
        or ""
    )
    providers: dict[str, list[tuple[int, str]]] = {}
    for index, model in enumerate(models.ids):
        provider, _, name = model.partition("/")
        providers.setdefault(provider, []).append((index, name))

    chosen: int | None = None
    page = int(view[1]) if view is not None else 0
    if view is not None and view[2] is not None:
        chosen, page = int(view[1]), int(view[2])
        if chosen >= len(providers):  # an old button; the list is shorter now
            chosen, page = None, 0
    if len(providers) == 1:
        chosen = 0  # nothing to choose between

    if chosen is None:
        heading = "Choose a provider."
        prefix, columns, size = "v", 2, _MD_PROVIDERS_PER_PAGE
        items = [
            {
                "text": _check(
                    f"{provider} ({len(found)})",
                    active=active.partition("/")[0] == provider,
                ),
                "callback_data": f"config:md:{prefix}{n}.0",
            }
            for n, (provider, found) in enumerate(providers.items())
        ]
    else:
        provider, found = list(providers.items())[chosen]
        heading = (
            f"Provider: <b>{html.escape(provider)}</b>\n\n"
            "Tap a model to use it in this chat from the next run."
        )
        prefix, columns, size = f"v{chosen}.", 1, _MD_MODELS_PER_PAGE
        pick = f"s{models.fingerprint}."
        items = [
            {
                "text": _check(name, active=active == f"{provider}/{name}"),
                "callback_data": f"config:md:{pick}{index}",
            }
            for index, name in found
        ]
        if len(providers) > 1:
            back = {"text": "← Back", "callback_data": "config:md:v0"}

    pages = (len(items) + size - 1) // size
    page = min(page, pages - 1)
    shown = items[page * size : (page + 1) * size]
    buttons = [shown[i : i + columns] for i in range(0, len(shown), columns)]
    if pages > 1:
        heading += f"\nPage {page + 1} of {pages}."
        buttons.append(
            [
                {"text": label, "callback_data": f"config:md:{prefix}{target}"}
                for label, target in (("‹ Prev", page - 1), ("Next ›", page + 1))
                if 0 <= target < pages
            ]
        )
    buttons.append([refresh, back])
    lines = [
        title,
        "",
        f"Model: <b>{_shown_model(active) if active else 'default'}</b>",
        heading,
        "",
        _learn_more("model-reasoning"),
    ]
    await _respond(ctx, "\n".join(lines), buttons)


# ---------------------------------------------------------------------------
# Reasoning
# ---------------------------------------------------------------------------

# #416: no `min` — Codex `minimal` is retired. A stale `config:rs:min` from a
# pre-upgrade message falls through to the page render (nothing persisted).
_RS_ACTIONS: dict[str, str] = {
    "low": "low",
    "med": "medium",
    "hi": "high",
    "xhi": "xhigh",
    "max": "max",
    # #846 (DEC-26): Codex only, where the model's catalogue lists it.
    "ult": "ultra",
    "per": "persistent",  # #1664
    # #1519: Pi and OpenCode. `mini`, not `min`, so a stale Codex
    # `config:rs:min` still persists nothing (#416).
    "off": "off",
    "mini": "minimal",
}

_RS_LABELS: dict[str, str] = {v: k for k, v in _RS_ACTIONS.items()}


def _antigravity_runner_and_model(
    runtime: TransportRuntime, override_model: str | None
) -> tuple[Any, str | None]:
    """The agy runner and the model a plain message in this chat would use
    (chat override, then ``[antigravity] model``, else agy's default)."""
    try:
        runner = runtime.resolve_runner(
            resume_token=None, engine_override="antigravity"
        ).runner
    except Exception:  # noqa: BLE001 — a label must never break /config
        return None, override_model
    toml_model = getattr(runner, "model", None)
    model = override_model or (toml_model if isinstance(toml_model, str) else None)
    return runner, model or None


async def _antigravity_model_efforts(
    runner: Any, model: str | None
) -> tuple[str, ...] | None:
    """#558 (D29): ask agy which effort levels *model* accepts — a cached
    zero-token probe, bounded at 10 s. None when it can't say."""
    from ...utils import antigravity_quota

    if runner is None:
        return None
    levels: tuple[str, ...] | None = None
    with anyio.move_on_after(antigravity_quota.EFFORT_TIMEOUT_S + 1.0):
        levels = await antigravity_quota.agy_model_efforts(runner, model)
    return levels


def _effective_reasoning(
    engine: str, stored: str | None
) -> tuple[str | None, str | None]:
    """#416: ``(effective, ignored)`` for a stored reasoning level.

    A level the engine no longer allows runs on the engine default, so it is
    shown as the default with the ignored value named alongside.
    """
    from ..engine_overrides import reasoning_level_allowed, supports_reasoning

    if not stored:
        return None, None
    if supports_reasoning(engine) and not reasoning_level_allowed(engine, stored):
        return None, stored
    return stored, None


async def _codex_catalogue(
    runtime: TransportRuntime,
    context: RunContext | None,
    chat_id: int,
    override_model: str | None,
    *,
    max_age_s: float | None = None,
) -> tuple[Any, str | None, str]:
    """#846: Codex's catalogue (cached, or re-read once older than
    *max_age_s*; a zero-token app-server read bounded at 10 s), the model a
    plain message here would run and where that model comes from.
    ``(None, override, "")`` when it can't be read."""
    from pathlib import Path

    from ...runners import codex_reads
    from ...runners.codex import CodexRunner

    source = " (this chat)" if override_model else ""
    try:
        runner = runtime.resolve_runner(
            resume_token=None, engine_override="codex"
        ).runner
    except Exception:  # noqa: BLE001 — a label must never break /config
        return None, override_model, source
    if not isinstance(runner, CodexRunner):
        return None, override_model, source
    folder = await anyio.to_thread.run_sync(_project_cwd, runtime, context, chat_id)
    cwd = str(folder or Path.cwd())
    catalogue = None
    with anyio.move_on_after(codex_reads.READ_TIMEOUT_S + 1.0):
        try:
            catalogue = await codex_reads.get_catalogue(
                runner, cwd, max_age_s=max_age_s
            )
        except codex_reads.CodexReadError:
            catalogue = None  # logged by the cache
    if catalogue is None:
        return None, override_model, source
    if override_model:
        return catalogue, override_model, source
    if catalogue.config is not None and catalogue.config.model:
        return catalogue, catalogue.config.model, " (from your Codex config)"
    return catalogue, catalogue.default_model, " (Codex default)"


async def model_reasoning_levels(
    runtime: TransportRuntime,
    engine: str,
    model: str | None,
    *,
    context: RunContext | None,
    chat_id: int,
) -> tuple[tuple[str, ...], bool]:
    """#1700: ``(levels, known)`` for *model* (None: the engine's own), the one
    list `/reasoning`, its refusal and a `/config` tap offer and accept, and
    what the Reasoning page shows. Codex and Antigravity are asked when
    nothing is cached (zero-token, 10 s at most). ``known`` is False when they
    can't say (or Codex doesn't list the model): only the levels every model
    takes are offered then, so none is saved that the run would drop."""
    from ..engine_overrides import (
        AGY_FALLBACK_LEVELS,
        CODEX_FALLBACK_LEVELS,
        allowed_reasoning_levels,
        codex_cached_levels,
    )

    if engine == "codex":
        catalogue, model, _ = await _codex_catalogue(runtime, context, chat_id, model)
        info = catalogue.models.get(model or "") if catalogue else None
        # A read for another project still lists this account's models.
        levels = info.levels if info else codex_cached_levels(model)
        return (levels, True) if levels else (CODEX_FALLBACK_LEVELS, False)
    allowed = allowed_reasoning_levels(engine)
    if engine == "antigravity":
        runner, model = _antigravity_runner_and_model(runtime, model)
        available = await _antigravity_model_efforts(runner, model)
        if available is None:
            return AGY_FALLBACK_LEVELS, False
        return tuple(lv for lv in allowed if lv in available), True
    return allowed, True


async def _page_reasoning(ctx: CommandContext, action: str | None = None) -> None:
    from ..chat_prefs import shared_prefs_store
    from ..engine_overrides import (
        FREE_FORM_REASONING_ENGINES,
        allowed_reasoning_levels,
        get_reasoning_label,
        supports_reasoning,
        with_override,
    )

    config_path = ctx.config_path
    if config_path is None:
        await _respond(
            ctx,
            f"<b>🧠 Reasoning</b>\n\nUnavailable {NO_CONFIG_PATH}",
            [[{"text": "← Back", "callback_data": "config:home"}]],
        )
        return

    prefs = shared_prefs_store(config_path)
    chat_id = ctx.message.channel_id

    # Reasoning is engine-specific — guard against unsupported engines
    current_engine, _ = await _resolve_effective_engine(ctx)
    if not supports_reasoning(current_engine):
        await _respond(
            ctx,
            "<b>🧠 Reasoning</b>\n\nOnly available for engines that support reasoning levels.",
            [[{"text": "← Back", "callback_data": "config:home"}]],
        )
        return

    if action in _RS_ACTIONS:
        level = _RS_ACTIONS[action]
        # A stale button or crafted callback_data can name a level this
        # engine or model doesn't have (#309, #846): refuse it.
        tapped = await prefs.get_engine_override(chat_id, current_engine)
        allowed, _ = await model_reasoning_levels(
            ctx.runtime,
            current_engine,
            tapped.model if tapped else None,
            context=ctx.ambient_context,
            chat_id=chat_id,
        )
        if level not in allowed:
            logger.warning(
                "config.reasoning.unsupported_level",
                chat_id=chat_id,
                sender_id=ctx.message.sender_id,
                engine=current_engine,
                reasoning_level=level,
                allowed=sorted(allowed),
            )
            # #1700: say so, and show the levels there are.
            _set_late_toast(ctx, f"{level} isn't available for this model.")
            await _page_reasoning(ctx)
            return
        current = await prefs.get_engine_override(chat_id, current_engine)
        updated = with_override(current, reasoning=level)
        await prefs.set_engine_override(chat_id, current_engine, updated)
        logger.info(
            "config.reasoning.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            engine=current_engine,
            reasoning_level=level,
        )
        _set_late_toast(ctx, _TOAST_LABELS["rs"][action])
        await _page_home(ctx)
        return
    elif action == "clr":
        current = await prefs.get_engine_override(chat_id, current_engine)
        updated = with_override(current, reasoning=None)
        await prefs.set_engine_override(chat_id, current_engine, updated)
        logger.info(
            "config.reasoning.cleared",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            engine=current_engine,
        )
        _set_late_toast(ctx, _TOAST_LABELS["rs"][action])
        await _page_home(ctx)
        return

    from ..engine_overrides import get_engine_default_reasoning

    override = await prefs.get_engine_override(chat_id, current_engine)
    reasoning, ignored = _effective_reasoning(
        current_engine, override.reasoning if override else None
    )
    if reasoning:
        current_label = reasoning
    elif ignored:
        current_label = f"default ({ignored} not supported \N{EM DASH} ignored)"
    else:
        engine_default = get_engine_default_reasoning(current_engine)
        current_label = f"default ({engine_default})" if engine_default else "default"

    levels = allowed_reasoning_levels(current_engine)
    # #558 (D29): agy's levels depend on the model. Asked here — on a page
    # open, never on a button tap (those return above) — and cached.
    agy_lines: list[str] = []
    if current_engine == "antigravity":
        agy_runner, agy_model = _antigravity_runner_and_model(
            ctx.runtime, override.model if override else None
        )
        available = await _antigravity_model_efforts(agy_runner, agy_model)
        model_label = (
            html.escape(redact_url_secrets(agy_model)[:80])
            if agy_model
            else "agy default"
        )
        if available is None:
            from ..engine_overrides import AGY_FALLBACK_LEVELS

            levels = AGY_FALLBACK_LEVELS
            agy_lines = [
                f"Model: <b>{model_label}</b>",
                "<i>Couldn't ask agy which levels this model supports"
                " \N{EM DASH} showing the usual three.</i>",
            ]
        else:
            levels = tuple(lv for lv in levels if lv in available)
            supports = (
                f"supports {', '.join(available)}" if available else "fixed effort"
            )
            agy_lines = [f"Model: <b>{model_label}</b> · {supports}"]
            if reasoning and reasoning not in available:
                current_label = (
                    f"default ({reasoning} isn't available for this model"
                    " \N{EM DASH} ignored)"
                )
                reasoning = None

    codex_descriptions: dict[str, str] | None = None
    codex_lines: list[str] = []
    if current_engine == "codex":
        # #846: the model's levels, descriptions and default from Codex's own
        # model/list + config/read. On a page open only (taps return above).
        from ...runners.codex_reads import REASONING_PAGE_MAX_AGE_S
        from ..engine_overrides import CODEX_FALLBACK_LEVELS, codex_default_level

        catalogue, model, source = await _codex_catalogue(
            ctx.runtime,
            ctx.ambient_context,
            chat_id,
            override.model if override else None,
            max_age_s=REASONING_PAGE_MAX_AGE_S,  # #1412
        )
        info = catalogue.models.get(model or "") if catalogue else None
        if catalogue is None or info is None:
            levels = CODEX_FALLBACK_LEVELS
            if model:
                codex_lines.append(f"Model: <b>{_shown_model(model[:80])}</b>{source}")
            codex_lines.append(
                "<i>Couldn't ask Codex which levels this model supports"
                " — showing the usual four.</i>"
            )
        else:
            levels = info.levels
            codex_descriptions = info.descriptions
            codex_lines.append(
                f"Model: <b>{_shown_model((model or '')[:80])}</b>{source}"
            )
            default = codex_default_level(catalogue, model)
            if reasoning and reasoning not in levels:
                current_label = (
                    f"default ({reasoning} isn't available for this model — ignored)"
                )
                reasoning = None
            elif not reasoning and not ignored and default:
                current_label = f"default ({default})"

    level_descriptions: list[str] = []
    if codex_descriptions is not None:
        for lv in levels:
            note = codex_descriptions.get(lv) or ""
            if lv == "ultra":
                # Untether's additions: ultra delegates, so it spends fastest.
                note += " (Codex may start sub-agents)"
            elif lv == "persistent":
                # #1664: Codex's persistent mode may work for hours on one run.
                note += " (a run can go on for hours)"
            text = f" — {html.escape(note.strip())}" if note.strip() else ""
            level_descriptions.append(f"• <b>{lv}</b>{text}")
    else:
        # Fixed wording only when Codex's own descriptions aren't shown.
        if "off" in levels:
            level_descriptions.append("• <b>off</b> — no extended thinking")
        if "minimal" in levels:
            level_descriptions.append("• <b>minimal</b> — lightest thinking")
        if "low" in levels or "medium" in levels or "high" in levels:
            present = [
                f"<b>{lv}</b>" for lv in ("low", "medium", "high") if lv in levels
            ]
            level_descriptions.append(f"• {' · '.join(present)} — balanced options")
        if "xhigh" in levels:
            level_descriptions.append("• <b>xhigh</b> — most thorough (slowest)")
        if "max" in levels:
            level_descriptions.append(
                "• <b>max</b> — deepest thinking (slowest, costliest)"
            )

    rs_label = get_reasoning_label(current_engine)
    rs_label_lower = rs_label.lower()

    lines = [
        f"<b>🧠 {rs_label}</b>",
        "",
        "How deeply the model thinks before answering.",
        "Higher = more thorough but slower and costlier.",
        "",
        *level_descriptions,
        "",
        f"ℹ️ <i>Default: uses engine's own {rs_label_lower} level</i>",
        "",
        f"Engine: <b>{current_engine}</b>",
        *agy_lines,
        *codex_lines,
        *(
            [
                "<i>OpenCode variants depend on the provider and model;"
                " these are common ones. Set another with"
                " /reasoning set &lt;name&gt;.</i>"
            ]
            if current_engine in FREE_FORM_REASONING_ENGINES
            else []
        ),
        f"Current: <b>{html.escape(current_label, quote=False)}</b>",
        "",
        _learn_more("model-reasoning", "set-reasoning-level"),
    ]

    # Build level buttons dynamically based on engine
    _LEVEL_BUTTON_MAP: dict[str, tuple[str, str]] = {
        "off": ("Off", "off"),
        "minimal": ("Minimal", "mini"),
        "low": ("Low", "low"),
        "medium": ("Medium", "med"),
        "high": ("High", "hi"),
        "xhigh": ("Xhigh", "xhi"),
        "max": ("Max", "max"),
        "ultra": ("Ultra", "ult"),
        "persistent": ("Persistent", "per"),
    }
    level_buttons: list[dict[str, str]] = []
    for level in levels:
        label, action_key = _LEVEL_BUTTON_MAP[level]
        level_buttons.append(
            {
                "text": _check(label, active=reasoning == level),
                "callback_data": f"config:rs:{action_key}",
            }
        )
    # Split into rows of 3
    button_rows = [level_buttons[i : i + 3] for i in range(0, len(level_buttons), 3)]

    buttons = [
        *button_rows,
        [
            {"text": "Clear override", "callback_data": "config:rs:clr"},
            {"text": "← Back", "callback_data": "config:home"},
        ],
    ]

    await _respond(ctx, "\n".join(lines), buttons)


# ---------------------------------------------------------------------------
# Ask questions
# ---------------------------------------------------------------------------


async def _page_ask_questions(ctx: CommandContext, action: str | None = None) -> None:
    from ..chat_prefs import shared_prefs_store
    from ..engine_overrides import ask_questions_supported, with_override

    config_path = ctx.config_path
    if config_path is None:
        await _respond(
            ctx,
            f"<b>❓ Ask mode</b>\n\nUnavailable {NO_CONFIG_PATH}",
            [[{"text": "← Back", "callback_data": "config:home"}]],
        )
        return

    prefs = shared_prefs_store(config_path)
    chat_id = ctx.message.channel_id

    # Claude Code, Antigravity with Untether's agy plugin (#980), Codex on the
    # app-server transport (#965)
    current_engine, _ = await _resolve_effective_engine(ctx)
    codex = current_engine == "codex"
    if not ask_questions_supported(
        current_engine, transport=_codex_transport(ctx) if codex else None
    ):
        await _respond(
            ctx,
            "<b>❓ Ask mode</b>\n\nAvailable for Claude Code, for Codex"
            ' with <code>transport = "app-server"</code> (Plan mode), and for'
            " Antigravity once Untether's agy plugin is installed on the host"
            " (<code>untether agy-gate install</code>).",
            [[{"text": "← Back", "callback_data": "config:home"}]],
        )
        return

    engine = current_engine

    if action == "on":
        current = await prefs.get_engine_override(chat_id, engine)
        updated = with_override(current, ask_questions=True)
        await prefs.set_engine_override(chat_id, engine, updated)
        logger.info(
            "config.ask_questions.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            value=True,
        )
        await _page_home(ctx)
        return
    elif action == "off":
        current = await prefs.get_engine_override(chat_id, engine)
        updated = with_override(current, ask_questions=False)
        await prefs.set_engine_override(chat_id, engine, updated)
        logger.info(
            "config.ask_questions.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            value=False,
        )
        await _page_home(ctx)
        return
    elif action == "clr":
        current = await prefs.get_engine_override(chat_id, engine)
        updated = with_override(current, ask_questions=None)
        await prefs.set_engine_override(chat_id, engine, updated)
        logger.info(
            "config.ask_questions.cleared",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
        )
        await _page_home(ctx)
        return

    override = await prefs.get_engine_override(chat_id, engine)
    aq = override.ask_questions if override else None
    if aq is True:
        current_label = "on"
    elif aq is False:
        current_label = "off"
    else:
        current_label = "on"

    lines = [
        f"<b>❓ {_CODEX_ASK_LABEL if codex else 'Ask mode'}</b>",
        "",
        "Let the agent ask you questions mid-task instead of guessing.",
        "Answers appear as tappable buttons.",
        *(
            [
                "Codex asks mostly in Plan mode (<code>/planmode on</code>). With"
                " this off it can still ask, without a card, and wait for hours:"
                " /cancel ends the run."
            ]
            if codex
            else []
        ),
        "",
        "• <b>on</b> — questions shown with option buttons (default)",
        "• <b>off</b> — agent makes its best guess and continues",
        "",
        f"Current: <b>{current_label}</b>",
        "",
        _learn_more("interactive-approval", "answering-questions"),
    ]

    buttons = [
        _toggle_row(
            "Ask",
            current=aq,
            default=True,
            on_data="config:aq:on",
            off_data="config:aq:off",
            clr_data="config:aq:clr",
        ),
        [{"text": "← Back", "callback_data": "config:home"}],
    ]

    await _respond(ctx, "\n".join(lines), buttons)


# ---------------------------------------------------------------------------
# Antigravity: Telegram approvals gate status (#980) — read-only
# ---------------------------------------------------------------------------


_BACKTICK_SPAN = re.compile(r"`([^`]+)`")


def _code_spans(text: str) -> str:
    """#1077: escape plain text for the page, rendering its `…` spans (CLI
    commands in shared reason texts) as <code> instead of literal backticks."""
    return _BACKTICK_SPAN.sub(r"<code>\1</code>", html.escape(text))


def _project_cwd(
    runtime: TransportRuntime, context: RunContext | None, chat_id: int
) -> Any:
    """The folder a plain message in this chat runs in, or None. Blocking
    (git), so callers run it in a worker thread (#1298)."""
    try:
        return runtime.resolve_run_cwd(
            context or runtime.default_context_for_chat(chat_id)
        )
    except Exception:  # noqa: BLE001 — a status line must never break /config
        return None


def _chat_project_cwd(ctx: CommandContext) -> Any:
    return _project_cwd(ctx.runtime, ctx.ambient_context, ctx.message.channel_id)


async def _page_agy_gate(ctx: CommandContext, action: str | None = None) -> None:
    """REVIEW-2 m3: status only. Installing writes into ``~/.gemini`` and is
    host-wide, so it is a host command, never a button. ``Re-check`` only
    re-runs agy's own ``-p /hooks`` listing for this chat's project. #1032:
    the chat's Ask me trust record for the project, and ``Revoke trust``
    (``rv``, admin-gated) to remove it."""
    from ...antigravity import gate_plugin, gate_precheck

    cwd = await anyio.to_thread.run_sync(_chat_project_cwd, ctx)
    note: str | None = None
    if action == "rc":
        if cwd is None:
            note = "No project folder for this chat, so there is nothing to check."
        else:
            gate_precheck.clear_cache(cwd)
            runner, _model = _antigravity_runner_and_model(ctx.runtime, None)
            if runner is None:
                note = "Antigravity isn't set up on this Untether instance."
            else:
                with anyio.move_on_after(gate_precheck.HOOKS_TIMEOUT_S + 5):
                    await gate_precheck.check(runner, cwd, use_cache=False)
                logger.info(
                    "config.agy_gate.rechecked",
                    chat_id=ctx.message.channel_id,
                    sender_id=ctx.message.sender_id,
                )

    from ...antigravity import gate_trust
    from . import antigravity_trust

    chat_id = ctx.message.channel_id
    root = antigravity_trust.record_root(cwd)
    if action == "rv":
        revoked = (
            antigravity_trust.revoke(
                ctx.config_path, chat_id, root, sender_id=ctx.message.sender_id
            )
            if root is not None
            else None
        )
        if revoked is None:
            note = "Nothing is trusted for this chat's project."
        elif revoked:
            note = "Trust removed. The next Ask me message here asks again."
        else:
            note = (
                "Trust removed, but Untether couldn't save that, so it may come"
                " back after a restart. Check the folder beside untether.toml."
            )
    store = antigravity_trust.trust_store(ctx.config_path)
    record = store.get(chat_id, root) if store is not None and root else None

    install = await anyio.to_thread.run_sync(gate_plugin.inspect_install)
    latest = gate_precheck.latest(cwd)
    lines = [
        "<b>🔐 Telegram approvals</b> <i>(Antigravity)</i>",
        "",
        "Untether's agy plugin lets an Antigravity run ask you questions"
        " (buttons here, or reply with text), take a message while it works"
        " (Follow-up: steer) and, in <b>Ask me</b> mode, ask before shell"
        " commands, web, MCP and files outside the project. It only acts on"
        " agy runs Untether starts.",
        "",
        f"Plugin: <b>{html.escape(install.summary())}</b>",
    ]
    if install.present:
        lines.append(f"Approval and question wait: <b>{install.wait_s or '—'} s</b>")
    if cwd is None:
        lines.append("This chat: <i>no project folder</i>")
    elif latest is None:
        lines.append(
            "This chat's project: <i>not checked yet</i> (checked before the"
            " next Antigravity run, or tap Re-check)"
        )
    elif latest.ok and not install.ready:
        # #1077: a cached pass predates the plugin's current state; runs
        # check the plugin first, so the project isn't ready either.
        lines.append(
            "This chat's project: <b>not ready</b> — the plugin above isn't"
            " ready (the last project check passed before that)"
        )
    elif latest.ok:
        lines.append("This chat's project: <b>ready</b> (agy lists the hooks)")
    else:
        lines.append(
            "This chat's project: <b>not ready</b> — "
            + _code_spans(gate_precheck.reason_text(latest.reason))
        )
    if latest is not None and latest.foreign_sources:
        shown = ", ".join(latest.foreign_sources[:5])
        lines.append(f"Other agy hooks here: <code>{html.escape(shown)}</code>")
    if record is not None and root is not None:
        # #1032: this chat's Ask me trust record for the project.
        items = [*record.paths, *record.groups]
        shown = ", ".join(items[:5]) + (
            f" and {len(items) - 5} more" if len(items) > 5 else ""
        )
        day = time.strftime("%Y-%m-%d", time.localtime(record.at))
        line = (
            f"Trusted agy config for Ask me: <code>{html.escape(shown)}</code>"
            f" · digest <code>{record.fp[:12]}</code> · trusted {day}"
        )
        known, now = gate_trust.latest(chat_id, root)
        if known and now != record.fp:
            line += " <i>(changed since, so Ask me asks again)</i>"
        lines.append(line)
    if note is not None:
        lines += ["", html.escape(note)]
    lines += [
        "",
        "Install writes only <code>~/.gemini/config/plugins/untether-gate/</code>"
        " (three files), through agy's own <code>agy plugin install</code>. It"
        " is host-wide, so it is done on the host, not from Telegram:",
        "<code>untether agy-gate install</code>",
        "<code>untether agy-gate uninstall</code>",
        "<code>untether agy-gate status --project &lt;folder&gt;</code>",
        "",
        _learn_more("antigravity", "telegram-questions-and-steer"),
    ]
    buttons = [
        [
            {"text": "🔄 Re-check", "callback_data": "config:gt:rc"},
            {"text": "← Back", "callback_data": "config:home"},
        ]
    ]
    if record is not None:
        buttons.insert(
            0, [{"text": "🔒 Revoke trust", "callback_data": "config:gt:rv"}]
        )
    await _respond(ctx, "\n".join(lines), buttons)


# #1115: what an unset Diff preview does (page text and its "Current:" line).
_DP_UNSET_TEXT = "approval cards show the diff; edits aren't held to preview it"

# #1147: Claude's diff gate (``claude.py`` stage 6) only sees an Edit, Write
# or Bash that Claude Code itself sends for approval, only runs outside the
# prompting modes (``not state.prompting_mode``), and stands down for the
# rest of a reply once a plan or a held edit is approved
# (``_PLAN_EXIT_APPROVED``, #283/#369). What On really holds therefore
# depends on the chat's resolved permission mode. Antigravity's page keeps
# the plain wording plus its own Ask me note; its home hint follows the
# mode (#1167, :func:`_agy_dp_hint`).
_DP_ON_TEXT = "edits wait for your approval, with the diff"
_DP_ON_CLAUDE_TEXT = (
    "an edit or command that reaches Untether for approval waits for your"
    " tap, with the diff"
)
# Per-mode note tails, after "In this chat's Permission mode (<b>X</b>), ".
# plan / plan-auto: the CLI sends a non-plan-file write to stage 6
# (``decision_reason_type: "mode"``, CLI 2.1.285+) only before the plan is
# approved; plan-auto's rubber stamp approves it for you. auto: in-project
# edits are approved by the CLI itself and the rest go to its classifier;
# only protected paths and the classifier's fallback prompt reach stage 6.
_DP_ON_MODE_NOTES: dict[str, str] = {
    "plan": (
        "that's an edit or command Claude tries before you approve its plan."
        " Once you approve the plan, or one held edit, the rest of that reply"
        " runs without asking."
    ),
    CLAUDE_PLAN_AUTO_MODE: (
        "the plan is approved for you, so only an edit or command Claude tries"
        " before its plan is held; the edits that carry out the plan run"
        " without asking."
    ),
    "auto": (
        "Claude Code approves edits inside the project itself and sends other"
        " actions to its classifier, so only what it still asks about reaches"
        " Untether: protected files, or actions after repeated classifier"
        " blocks."
    ),
    "dontAsk": (
        "edits and commands are pre-approved and anything else is refused, so"
        " On rarely holds anything."
    ),
    "bypassPermissions": (
        "Claude Code skips its permission checks, so On rarely holds anything."
    ),
}
_DP_ON_MODE_HINTS: dict[str, str] = {
    "plan": "edits before plan approval wait",
    CLAUDE_PLAN_AUTO_MODE: "rarely holds: plans auto-approved",
    "auto": "only edits Claude Code asks about",
    "dontAsk": "rarely holds in this mode",
    "bypassPermissions": "rarely holds in this mode",
}
_DP_ON_PROMPTING_HINT = "nothing extra in this mode"
_DP_ON_UNKNOWN_HINT = "edits sent for approval wait"


# #1167: agy's gate shows cards only in Ask me (``GateRun.required``); in
# Workspace, Plan first and Full access it gives no decision and agy's own
# check (or the bypass flag) decides, so Diff preview — on, off or unset —
# changes nothing there. Same wording as the Diff preview page's agy note.
_DP_AGY_OTHER_MODE_HINT = "only in Ask me"


def _agy_dp_hint(mode: str | None) -> str | None:
    """The agy home hint for Diff preview outside Ask me, whatever its value;
    ``None`` in Ask me, where the shared ``dp`` hints are true. *mode* is the
    chat's effective stored mode (unknown → Workspace, as the runner)."""
    if agy_mode.canonical_mode(mode) == "ask":
        return None
    return _DP_AGY_OTHER_MODE_HINT


def _dp_home_suffix(hint: str | None, dp_label: str) -> str:
    """The home-page Diff preview hint: the engine/mode-specific *hint* when
    there is one (#1147, #1167), else the shared ``dp`` hint."""
    return f"  · {hint}" if hint is not None else _home_hint("dp", dp_label)


def _claude_resolved_mode(engine_override: Any, runtime: Any) -> str | None:
    """The permission mode a plain Claude message in this chat runs with:
    the chat's override, then ``[engines.claude] permission_mode`` (the
    runner's own precedence in ``_effective_permission_mode``)."""
    mode = getattr(engine_override, "permission_mode", None)
    if isinstance(mode, str) and mode:
        return mode
    if runtime is None:
        return None
    try:
        resolved = runtime.resolve_runner(resume_token=None, engine_override="claude")
    except Exception:  # noqa: BLE001 — a label must never break /config
        return None
    value = getattr(resolved.runner, "permission_mode", None)
    return value if isinstance(value, str) and value else None


def _claude_dp_on_hint(mode: str | None) -> str:
    """#1147: the home-line hint for Claude's Diff preview On in *mode*."""
    if mode is None:
        return _DP_ON_UNKNOWN_HINT
    if is_claude_prompting_mode(mode):
        return _DP_ON_PROMPTING_HINT
    return _DP_ON_MODE_HINTS.get(mode, _DP_ON_UNKNOWN_HINT)


def _claude_dp_on_note(mode: str | None) -> str | None:
    """#1147: the page note saying what Claude's Diff preview On holds in
    *mode*, or None when the mode is unknown."""
    if mode is None:
        return None
    ui_name = html.escape(mode_display(mode)[0])
    lead = f"In this chat's Permission mode (<b>{ui_name}</b>), "
    if is_claude_prompting_mode(mode):
        # A prompting mode asks through Claude Code itself; the diff gate
        # never runs there, so On adds no wait.
        note = (
            f"{lead}Claude Code asks you itself and its cards show the diff,"
            " so On holds nothing extra"
        )
        if mode == "acceptEdits":
            return note + ": edits inside the project still run without asking."
        return note + "."
    tail = _DP_ON_MODE_NOTES.get(mode)
    return None if tail is None else lead + tail


async def _page_diff_preview(ctx: CommandContext, action: str | None = None) -> None:
    from ..chat_prefs import shared_prefs_store
    from ..engine_overrides import diff_preview_supported, with_override

    config_path = ctx.config_path
    if config_path is None:
        await _respond(
            ctx,
            f"<b>📝 Diff preview</b>\n\nUnavailable {NO_CONFIG_PATH}",
            [[{"text": "← Back", "callback_data": "config:home"}]],
        )
        return

    prefs = shared_prefs_store(config_path)
    chat_id = ctx.message.channel_id

    # Claude Code, Antigravity with Untether's agy plugin (#1090), Codex on
    # the app-server transport (#963)
    current_engine, _ = await _resolve_effective_engine(ctx)
    if not diff_preview_supported(
        current_engine,
        transport=_codex_transport(ctx) if current_engine == "codex" else None,
    ):
        await _respond(
            ctx,
            "<b>📝 Diff preview</b>\n\nAvailable for Claude Code, for Codex"
            ' with <code>transport = "app-server"</code>, and for'
            " Antigravity once Untether's agy plugin is installed on the host"
            " (<code>untether agy-gate install</code>).",
            [[{"text": "← Back", "callback_data": "config:home"}]],
        )
        return

    engine = current_engine

    if action == "on":
        current = await prefs.get_engine_override(chat_id, engine)
        updated = with_override(current, diff_preview=True)
        await prefs.set_engine_override(chat_id, engine, updated)
        logger.info(
            "config.diff_preview.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            value=True,
        )
        await _page_home(ctx)
        return
    elif action == "off":
        current = await prefs.get_engine_override(chat_id, engine)
        updated = with_override(current, diff_preview=False)
        await prefs.set_engine_override(chat_id, engine, updated)
        logger.info(
            "config.diff_preview.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            value=False,
        )
        await _page_home(ctx)
        return
    elif action == "clr":
        current = await prefs.get_engine_override(chat_id, engine)
        updated = with_override(current, diff_preview=None)
        await prefs.set_engine_override(chat_id, engine, updated)
        logger.info(
            "config.diff_preview.cleared",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
        )
        await _page_home(ctx)
        return

    override = await prefs.get_engine_override(chat_id, engine)
    dp = override.diff_preview if override else None
    # #1115: unset isn't off — the cards that appear show the diff
    # (``diff_preview is not False``), but no edit is held for a preview
    # (``diff_preview is True``). Same for Claude and agy's Ask me.
    if dp is True:
        current_label = "<b>on</b>"
    elif dp is False:
        current_label = "<b>off</b>"
    else:
        current_label = f"<b>default</b> — {_DP_UNSET_TEXT}"

    on_text = _DP_ON_TEXT
    on_note: str | None = None
    if engine == "claude":
        on_text = _DP_ON_CLAUDE_TEXT
        on_note = _claude_dp_on_note(_claude_resolved_mode(override, ctx.runtime))
    elif engine == "codex":
        # #963: Codex decides when to ask; nothing is held for a preview.
        on_text = "approval cards show the diff"
        on_note = (
            "Codex: file-change cards in Ask me and Ask before writes. To see"
            " every write, pick <b>Ask before writes</b>."
        )

    lines = [
        "<b>📝 Diff preview</b>",
        "",
        "See what the agent wants to change before you approve it.",
        "Shows a compact diff of edits and commands.",
        "",
        f"• <b>on</b> — {on_text}",
        "• <b>off</b> — show approval buttons only, without the diff",
        f"• <b>default</b> (not set) — {_DP_UNSET_TEXT}",
        "",
    ]
    if on_note is not None:
        lines += [on_note, ""]  # #1147
    if engine == "antigravity":
        # #1090: the gate's cards exist only in Ask me.
        lines += [
            "Antigravity: only in <b>Ask me</b> (Permission mode). On, edits"
            " inside the project ask too, with the diff; off, an edit card"
            " names the file without the diff. Commands always show.",
            "",
        ]
    lines += [
        f"Current: {current_label}",
        "",
        _learn_more("interactive-approval", "diff-previews"),
    ]

    buttons = [
        _toggle_row(
            "Diff",
            current=dp,
            default=None,
            on_data="config:dp:on",
            off_data="config:dp:off",
            clr_data="config:dp:clr",
        ),
        [{"text": "← Back", "callback_data": "config:home"}],
    ]

    await _respond(ctx, "\n".join(lines), buttons)


# ---------------------------------------------------------------------------
# Web search (#423, Codex only)
# ---------------------------------------------------------------------------

# action -> stored value (None = Codex's own config) and Codex's mode name.
_WS_ACTIONS: dict[str, tuple[bool | None, str | None]] = {
    "def": (None, None),
    "live": (True, "live"),
    "off": (False, "disabled"),
}


def _ws_label(value: bool | None) -> str:
    return "Codex default" if value is None else ("live" if value else "off")


def _ws_offered(catalogue: Any) -> tuple[bool, frozenset[str]]:
    """(provider can search, actions offered) from Codex's own
    modelProvider/capabilities + configRequirements reads (None: unknown,
    so everything is offered and Codex validates)."""
    if catalogue is None:
        return True, frozenset(_WS_ACTIONS)
    if catalogue.web_search_supported is False:
        return False, frozenset()
    allowed = catalogue.web_search_allowed
    return True, frozenset(
        key
        for key, (_value, mode) in _WS_ACTIONS.items()
        if mode is None or allowed is None or mode in allowed
    )


async def _page_web_search(ctx: CommandContext, action: str | None = None) -> None:
    from pathlib import Path

    from ...runners import codex_reads
    from ..chat_prefs import shared_prefs_store
    from ..engine_overrides import WEB_SEARCH_SUPPORTED_ENGINES, with_override

    back = [[{"text": "← Back", "callback_data": "config:home"}]]
    config_path = ctx.config_path
    if config_path is None:
        await _respond(
            ctx, f"<b>🌐 Web search</b>\n\nUnavailable {NO_CONFIG_PATH}", back
        )
        return
    current_engine, _ = await _resolve_effective_engine(ctx)
    if current_engine not in WEB_SEARCH_SUPPORTED_ENGINES:
        await _respond(ctx, "<b>🌐 Web search</b>\n\nAvailable for Codex.", back)
        return
    prefs = shared_prefs_store(config_path)
    chat_id = ctx.message.channel_id

    if action in _WS_ACTIONS:
        # A tap never reads: check against the cached catalogue only.
        _ok, offered = _ws_offered(codex_reads.peek_catalogue("codex"))
        tapped = action
        if tapped not in offered:
            logger.warning(
                "config.web_search.not_offered",
                chat_id=chat_id,
                sender_id=ctx.message.sender_id,
                action=tapped,
            )
            await _page_home(ctx)
            return
        value = _WS_ACTIONS[action][0]
        current = await prefs.get_engine_override(chat_id, current_engine)
        await prefs.set_engine_override(
            chat_id, current_engine, with_override(current, web_search=value)
        )
        logger.info(
            "config.web_search.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            value=_ws_label(value),
        )
        await _page_home(ctx)
        return

    catalogue = None
    runner = None
    try:
        runner = ctx.runtime.resolve_runner(
            resume_token=None, engine_override="codex"
        ).runner
    except Exception:  # noqa: BLE001 — the page still renders
        runner = None
    from ...runners.codex import CodexRunner

    if isinstance(runner, CodexRunner):
        cwd = str(await anyio.to_thread.run_sync(_chat_project_cwd, ctx) or Path.cwd())
        with anyio.move_on_after(codex_reads.READ_TIMEOUT_S + 1.0):
            try:
                catalogue = await codex_reads.get_catalogue(runner, cwd)
            except codex_reads.CodexReadError:
                catalogue = None  # logged by the cache
    can_search, offered = _ws_offered(catalogue)
    override = await prefs.get_engine_override(chat_id, current_engine)
    value = override.web_search if override else None
    lines = [
        "<b>🌐 Web search</b>",
        "",
        "<b>Codex default</b>: whatever your Codex config says (normally cached"
        " search from an OpenAI index, no live browsing).",
        "<b>Live</b>: Codex can search the live web.",
        "<b>Off</b>: turns off Codex's built-in web search. ChatGPT apps"
        " connected to your account can still reach the web.",
        "",
        "<i>A resumed session may keep the search tool it already used.</i>",
        "",
    ]
    learn = _learn_more("inline-settings", "engine-aware-visibility")
    if not can_search:
        lines += ["This Codex model provider has no web search.", "", learn]
        await _respond(ctx, "\n".join(lines), back)
        return
    lines += [f"Current: <b>{_ws_label(value)}</b>", "", learn]
    labels = {"def": "Codex default", "live": "Live", "off": "Off"}
    row = [
        {
            "text": _check(labels[key], active=_WS_ACTIONS[key][0] == value),
            "callback_data": f"config:ws:{key}",
        }
        for key in _WS_ACTIONS
        if key in offered
    ]
    await _respond(ctx, "\n".join(lines), [row, *back])


# ---------------------------------------------------------------------------
# Cost & usage (merged API cost + subscription usage)
# ---------------------------------------------------------------------------


async def _page_cost_usage(ctx: CommandContext, action: str | None = None) -> None:
    from ..chat_prefs import shared_prefs_store
    from ..engine_overrides import (
        API_COST_SUPPORTED_ENGINES,
        SUBSCRIPTION_USAGE_SUPPORTED_ENGINES,
        with_override,
    )

    config_path = ctx.config_path
    if config_path is None:
        await _respond(
            ctx,
            f"<b>💰 Cost & usage</b>\n\nUnavailable {NO_CONFIG_PATH}",
            [[{"text": "← Back", "callback_data": "config:home"}]],
        )
        return

    prefs = shared_prefs_store(config_path)
    chat_id = ctx.message.channel_id

    current_engine, _ = await _resolve_effective_engine(ctx)

    has_api_cost = current_engine in API_COST_SUPPORTED_ENGINES
    has_sub_usage = current_engine in SUBSCRIPTION_USAGE_SUPPORTED_ENGINES

    if not has_api_cost and not has_sub_usage:
        await _respond(
            ctx,
            (
                "<b>💰 Cost & usage</b>\n\n"
                f"Not available for <b>{current_engine}</b>.\n"
                "API cost works with Claude Code and OpenCode.\n"
                "Subscription usage needs an engine that reports its plan"
                " limits.\n"
                "Send /usage for this chat's last-session token totals."
            ),
            [[{"text": "← Back", "callback_data": "config:home"}]],
        )
        return

    # --- Actions: ac_on/ac_off/ac_clr, su_on/su_off/su_clr, bg_on/bg_off/bg_clr, bc_on/bc_off/bc_clr ---
    if action and "_" in action:
        prefix, act = action.split("_", 1)
        current = await prefs.get_engine_override(chat_id, current_engine)
        ac_val = current.show_api_cost if current else None
        su_val = current.show_subscription_usage if current else None
        bg_val = current.budget_enabled if current else None
        bc_val = current.budget_auto_cancel if current else None

        if prefix == "ac" and has_api_cost:
            ac_val = {"on": True, "off": False, "clr": None}[act]
            logger.info(
                "config.api_cost.set",
                chat_id=chat_id,
                sender_id=ctx.message.sender_id,
                value=ac_val,
            )
        elif prefix == "su" and has_sub_usage:
            su_val = {"on": True, "off": False, "clr": None}[act]
            logger.info(
                "config.subscription_usage.set",
                chat_id=chat_id,
                sender_id=ctx.message.sender_id,
                value=su_val,
            )
        elif prefix == "bg":
            bg_val = {"on": True, "off": False, "clr": None}[act]
            logger.info(
                "config.budget_enabled.set",
                chat_id=chat_id,
                sender_id=ctx.message.sender_id,
                value=bg_val,
            )
        elif prefix == "bc":
            bc_val = {"on": True, "off": False, "clr": None}[act]
            logger.info(
                "config.budget_auto_cancel.set",
                chat_id=chat_id,
                sender_id=ctx.message.sender_id,
                value=bc_val,
            )

        updated = with_override(
            current,
            show_api_cost=ac_val,
            show_subscription_usage=su_val,
            budget_enabled=bg_val,
            budget_auto_cancel=bc_val,
        )
        await prefs.set_engine_override(chat_id, current_engine, updated)
        await _page_cost_usage(ctx)
        return

    # --- Display ---
    override = await prefs.get_engine_override(chat_id, current_engine)
    ac = override.show_api_cost if override else None
    su = override.show_subscription_usage if override else None
    # Unset per-chat values fall back to ``[footer]``, as on the home page.
    footer_cfg = _footer_defaults()
    ac_default = footer_cfg.show_api_cost
    su_default = footer_cfg.show_subscription_usage

    lines = [
        "<b>💰 Cost & usage</b>",
        "",
    ]

    if has_api_cost:
        ac_label = "on" if (ac if ac is not None else ac_default) else "off"
        lines.append(f"<b>API cost</b>: {ac_label}")
        lines.append("  Show cost, tokens, and time after each task.")
        lines.append("")

    if has_sub_usage:
        su_label = "on" if (su if su is not None else su_default) else "off"
        lines.append(f"<b>Subscription usage</b>: {su_label}")
        lines.append("  Show how much of your plan's usage limit is used.")
        lines.append("")

    # Budget section
    budget_cfg = None
    try:
        from ...settings import load_settings_if_exists

        result = load_settings_if_exists()
        budget_cfg = result[0].cost_budget if result else None
    except (OSError, ValueError, KeyError):
        pass

    bg = override.budget_enabled if override else None
    bc = override.budget_auto_cancel if override else None

    lines.append("<b>Budget</b>")
    if budget_cfg is not None:
        global_enabled = budget_cfg.enabled
        bg_label = (
            "on"
            if bg is True
            else ("off" if bg is False else ("on" if global_enabled else "off"))
        )
        lines.append(f"  Enabled: {bg_label}")
        if budget_cfg.max_cost_per_run is not None:
            lines.append(f"  Per-run limit: ${budget_cfg.max_cost_per_run:.2f}")
        if budget_cfg.max_cost_per_day is not None:
            lines.append(f"  Daily limit: ${budget_cfg.max_cost_per_day:.2f}")
        global_ac = budget_cfg.auto_cancel
        bc_label = (
            "on"
            if bc is True
            else ("off" if bc is False else ("on" if global_ac else "off"))
        )
        lines.append(f"  {_STOP_AT_LIMIT}: {bc_label}")
    else:
        bg_label = "on" if bg is True else "off"
        bc_label = "on" if bc is True else "off"
        lines.append(f"  Enabled: {bg_label}")
        lines.append(f"  {_STOP_AT_LIMIT}: {bc_label}")
    # #896: say exactly what the toggle does — and what it can't.
    lines.append(f"  {_STOP_AT_LIMIT_HELP}")
    lines.append("  Set limits in untether.toml [cost_budget] section.")
    lines.append("")

    lines.append(_learn_more("cost-budgets"))

    # Determine budget defaults from global config
    budget_default_enabled = budget_cfg.enabled if budget_cfg is not None else False
    budget_default_ac = budget_cfg.auto_cancel if budget_cfg is not None else False

    buttons: list[list[dict[str, str]]] = []

    if has_api_cost:
        buttons.append(
            _toggle_row(
                "Cost",
                current=ac,
                default=ac_default,
                on_data="config:cu:ac_on",
                off_data="config:cu:ac_off",
                clr_data="config:cu:ac_clr",
                compact=True,
            )
        )

    if has_sub_usage:
        buttons.append(
            _toggle_row(
                "Sub",
                current=su,
                default=su_default,
                on_data="config:cu:su_on",
                off_data="config:cu:su_off",
                clr_data="config:cu:su_clr",
                compact=True,
            )
        )

    buttons.append(
        _toggle_row(
            "Budget",
            current=bg,
            default=budget_default_enabled,
            on_data="config:cu:bg_on",
            off_data="config:cu:bg_off",
            clr_data="config:cu:bg_clr",
            compact=True,
        )
    )
    buttons.append(
        _toggle_row(
            _STOP_AT_LIMIT,
            current=bc,
            default=budget_default_ac,
            on_data="config:cu:bc_on",
            off_data="config:cu:bc_off",
            clr_data="config:cu:bc_clr",
            compact=True,
        )
    )

    buttons.append([{"text": "← Back", "callback_data": "config:home"}])

    await _respond(ctx, "\n".join(lines), buttons)


# ---------------------------------------------------------------------------
# Resume line
# ---------------------------------------------------------------------------


async def _page_resume_line(ctx: CommandContext, action: str | None = None) -> None:
    from ..chat_prefs import shared_prefs_store
    from ..engine_overrides import with_override

    config_path = ctx.config_path
    if config_path is None:
        await _respond(
            ctx,
            f"<b>↩️ Resume line</b>\n\nUnavailable {NO_CONFIG_PATH}",
            [[{"text": "← Back", "callback_data": "config:home"}]],
        )
        return

    prefs = shared_prefs_store(config_path)
    chat_id = ctx.message.channel_id
    current_engine, _ = await _resolve_effective_engine(ctx)

    if action in ("on", "off", "clr"):
        current = await prefs.get_engine_override(chat_id, current_engine)
        new_val = {"on": True, "off": False, "clr": None}[action]
        updated = with_override(current, show_resume_line=new_val)
        await prefs.set_engine_override(chat_id, current_engine, updated)
        logger.info(
            "config.resume_line.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            value=new_val,
        )
        await _page_home(ctx)
        return

    # Display
    override = await prefs.get_engine_override(chat_id, current_engine)
    rl = override.show_resume_line if override else None

    _resume_default = True
    try:
        from ...settings import load_settings_if_exists as _load_rl_cfg

        _rl_result = _load_rl_cfg()
        if _rl_result is not None:
            _resume_default = _rl_result[0].transports.telegram.show_resume_line
    except (OSError, ValueError, KeyError):
        pass

    rl_label = (
        "on"
        if rl is True
        else ("off" if rl is False else ("on" if _resume_default else "off"))
    )

    lines = [
        "<b>↩️ Resume line</b>",
        "",
        f"Current: <b>{rl_label}</b>",
        "",
        "Shows the engine's resume command in message footers.",
        "Reply to continue in Telegram, or copy-paste into your",
        "terminal to pick up the session in CLI.",
        "",
        _learn_more("conversation-modes", "resume-lines-in-chat-mode"),
    ]

    buttons = [
        _toggle_row(
            "Resume",
            current=rl,
            default=_resume_default,
            on_data="config:rl:on",
            off_data="config:rl:off",
            clr_data="config:rl:clr",
        ),
        [{"text": "← Back", "callback_data": "config:home"}],
    ]

    await _respond(ctx, "\n".join(lines), buttons)


# ---------------------------------------------------------------------------
# Info line (#243)
# ---------------------------------------------------------------------------


async def _page_info_line(ctx: CommandContext, action: str | None = None) -> None:
    from ..chat_prefs import shared_prefs_store
    from ..engine_overrides import with_override

    config_path = ctx.config_path
    if config_path is None:
        await _respond(
            ctx,
            f"<b>🏷 Info line</b>\n\nUnavailable {NO_CONFIG_PATH}",
            [[{"text": "← Back", "callback_data": "config:home"}]],
        )
        return

    prefs = shared_prefs_store(config_path)
    chat_id = ctx.message.channel_id
    current_engine, _ = await _resolve_effective_engine(ctx)
    override = await prefs.get_engine_override(chat_id, current_engine)

    if action in ("on", "off", "clr"):
        new_val = {"on": True, "off": False, "clr": None}[action]
        updated = with_override(override, show_info_line=new_val)
        await prefs.set_engine_override(chat_id, current_engine, updated)
        logger.info(
            "config.info_line.set",
            chat_id=chat_id,
            sender_id=ctx.message.sender_id,
            value=new_val,
        )
        await _page_home(ctx)
        return

    current = override.show_info_line if override else None
    default = _footer_defaults().show_info_line
    shown = default if current is None else current

    lines = [
        "<b>🏷 Info line</b>",
        "",
        f"Current: <b>{'on' if shown else 'off'}</b>",
        "",
        "Shows the project, branch, model and permission mode under each message.",
        "",
        f"This sets it for this chat's runs on <b>{current_engine}</b> only, "
        "and wins over <code>[footer] show_info_line</code> in "
        "<code>untether.toml</code>, the default for every chat and engine.",
        "",
        "⚠️ With it off, a reply can't read the project or branch from an old "
        "message. If that message shows a resume line, the reply goes back to "
        "its session's project until Untether restarts. Otherwise it runs in "
        "the project this chat or topic is set to. The resume line and "
        "warnings aren't affected.",
        "",
        _learn_more("context-resolution", "context-footer-dir"),
    ]

    buttons = [
        _toggle_row(
            "Info",
            current=current,
            default=default,
            on_data="config:il:on",
            off_data="config:il:off",
            clr_data="config:il:clr",
        ),
        [{"text": "← Back", "callback_data": "config:home"}],
    ]

    await _respond(ctx, "\n".join(lines), buttons)


# ---------------------------------------------------------------------------
# About
# ---------------------------------------------------------------------------

_REPO_URL = "https://github.com/littlebearapps/untether"


async def _page_about(ctx: CommandContext, action: str | None = None) -> None:
    from ... import __version__
    from ..backend import _build_versions_line

    lines = [
        "\N{DOG} <b>About Untether</b>",
        "",
        f"Version: <b>{__version__}</b>",
    ]

    versions_line = await _build_versions_line(tuple(ctx.runtime.engine_ids))
    if versions_line:
        lines.append(f"<code>{versions_line}</code>")

    lines.append("")
    lines.append(
        f'🔗 <a href="{_REPO_URL}">GitHub</a>'
        f' · <a href="{_BUG_REPORT_URL}">Report a bug</a>'
        f' · <a href="{_REPO_URL}/issues/new?template=feature_request.yml">Feature request</a>'
    )

    buttons = [[{"text": "← Back", "callback_data": "config:home"}]]
    await _respond(ctx, "\n".join(lines), buttons)


# ---------------------------------------------------------------------------
# Triggers (cron + webhook) master pause toggle (#294) + per-chat detail (#271)
# ---------------------------------------------------------------------------


_TRIGGER_LIST_CAP = 10


def _trigger_run_option_segs(trigger: Any, default_tz: str | None = None) -> str:
    """``model=`` / ``effort=`` / ``mode=`` segments for a cron or webhook row,
    then the run budgets (#1125), quiet end (#1220), today's runs and quiet
    hours (#1568), only for the options it sets (#743, #1122, #1412).
    Free-form, so escaped."""
    segs = ""
    if trigger.model:
        model = html.escape(_truncate_field(redact_url_secrets(trigger.model)))
        segs += f"model=<i>{model}</i> · "
    if trigger.reasoning:
        segs += f"effort=<i>{html.escape(trigger.reasoning)}</i> · "
    if trigger.permission_mode:
        segs += f"mode=<i>{html.escape(trigger.permission_mode)}</i> · "
    if trigger.max_turns is not None:
        segs += f"turns=<i>{trigger.max_turns}</i> · "
    if trigger.max_budget_usd is not None:
        segs += f"budget=<i>${trigger.max_budget_usd:.2f}</i> · "
    if trigger.max_elapsed_s is not None:
        segs += f"limit=<i>{trigger.max_elapsed_s}s</i> · "
    if trigger.quiet_unless_output:
        segs += "<i>quiet</i> · "
    if trigger.max_runs_per_day is not None:
        from ...triggers.caps import runs_today
        from ...triggers.cron import _resolve_now

        now = _resolve_now(
            datetime.datetime.now(datetime.UTC), trigger.timezone, default_tz
        )
        segs += f"runs=<i>{runs_today(trigger, now)}/{trigger.max_runs_per_day}</i> · "
    if trigger.quiet_hours is not None:
        segs += f"quiet <i>{trigger.quiet_hours.replace('-', '–')}</i> · "
    return segs


def _format_trigger_relative(ts: float | None) -> str:
    """Render a unix timestamp as a relative-time hint for the triggers page.

    Mirrors ``stats._format_last_run`` semantics so /config and /stats agree
    on phrasing.
    """
    import time

    if ts is None or ts <= 0:
        return "never"
    diff = time.time() - ts
    if diff < 60:
        return "just now"
    if diff < 3600:
        return f"{int(diff // 60)}m ago"
    if diff < 86400:
        return f"{int(diff // 3600)}h ago"
    return f"{int(diff // 86400)}d ago"


def _truncate_field(value: str | None, limit: int = 24) -> str:
    if not value:
        return "—"
    if len(value) <= limit:
        return value
    return value[: limit - 1] + "…"


async def _page_triggers(ctx: CommandContext, action: str | None = None) -> None:
    """Triggers control + per-chat visibility page.

    Lives on its own ``/config`` page distinct from ``/config → 📡 Listen``
    (the all/mentions chat-routing setting, renamed from Trigger in #297).
    Reached from the ``⏰ Triggers`` home button (#296). Pause/resume
    is the master kill-switch (#294). Below the controls, when triggers are
    configured for the current chat, the page lists each cron and webhook
    with its schedule/path, project, engine, and last-fired timestamp (#271
    Tier 2 + Tier 3).
    """
    from ...triggers.describe import describe_cron
    from ...triggers.history import get_last_fired

    mgr = ctx.trigger_manager
    chat_id = ctx.message.channel_id
    chat_id_int = chat_id if isinstance(chat_id, int) else None

    if mgr is None:
        await _respond(
            ctx,
            "<b>⏰ Triggers</b>\n\nUnavailable: set <code>[triggers] enabled = true</code>"
            " in <code>untether.toml</code> and restart to use crons and webhooks.\n\n"
            + _learn_more("webhooks-and-cron"),
            [[{"text": "← Back", "callback_data": "config:home"}]],
        )
        return

    cron_count = len(mgr.cron_ids())
    webhook_count = mgr.webhook_count
    has_any = cron_count > 0 or webhook_count > 0

    changed = False
    if action == "pause" and has_any and mgr.pause():
        changed = True
        logger.info(
            "config.triggers.paused",
            chat_id=chat_id_int,
            sender_id=ctx.message.sender_id,
            crons=cron_count,
            webhooks=webhook_count,
        )
    elif action == "resume" and mgr.resume():
        changed = True
        logger.info(
            "config.triggers.resumed",
            chat_id=chat_id_int,
            sender_id=ctx.message.sender_id,
            crons=cron_count,
            webhooks=webhook_count,
        )

    if action in ("pause", "resume"):
        # #1281: say what happened, not what the button asked for.
        _set_late_toast(
            ctx,
            _TOAST_LABELS["tg"][action]
            if changed
            else "No crons or webhooks to pause"
            if not has_any
            else "Nothing changed",
        )

    is_paused = mgr.is_paused

    lines = ["<b>⏰ Triggers</b>", ""]
    if not has_any:
        lines += [
            "No crons or webhooks configured.",
            "",
            "Add <code>[[triggers.crons]]</code> or <code>[[triggers.webhooks]]</code> "
            "entries to <code>untether.toml</code>.",
        ]
    else:
        if is_paused:
            lines += [
                "Status: <b>⏸ paused</b>",
                "",
                "Crons and webhooks are temporarily suspended.",
                f"<code>{cron_count}</code> cron{'s' if cron_count != 1 else ''} · "
                f"<code>{webhook_count}</code> "
                f"webhook{'s' if webhook_count != 1 else ''}",
                "",
                "Pause is in-memory only — triggers auto-resume on restart.",
            ]
        else:
            lines += [
                "Status: <b>active</b>",
                "",
                f"<code>{cron_count}</code> cron{'s' if cron_count != 1 else ''} · "
                f"<code>{webhook_count}</code> "
                f"webhook{'s' if webhook_count != 1 else ''}",
            ]

        # #271 Tier 2: per-chat trigger list. Only render when we can scope
        # to the current chat — without chat_id we'd risk showing another
        # group's triggers in a private chat.
        if chat_id_int is not None:
            default_tz = mgr.default_timezone
            chat_crons = mgr.crons_for_chat(
                chat_id_int, default_chat_id=ctx.default_chat_id
            )
            chat_webhooks = mgr.webhooks_for_chat(
                chat_id_int, default_chat_id=ctx.default_chat_id
            )

            if chat_crons:
                lines += ["", "<b>Crons</b>"]
                for cron in chat_crons[:_TRIGGER_LIST_CAP]:
                    schedule_text = describe_cron(
                        cron.schedule, cron.timezone or default_tz
                    )
                    last = _format_trigger_relative(get_last_fired("cron", cron.id))
                    lines.append(
                        f"<code>{cron.id}</code> · {schedule_text} · "
                        f"proj=<i>{_truncate_field(cron.project)}</i> · "
                        f"eng=<i>{_truncate_field(cron.engine)}</i> · "
                        f"{_trigger_run_option_segs(cron, default_tz)}"
                        f"last <i>{last}</i>"
                    )
                overflow = len(chat_crons) - _TRIGGER_LIST_CAP
                if overflow > 0:
                    lines.append(
                        f"…and {overflow} more (see <code>untether.toml</code>)"
                    )

            if chat_webhooks:
                lines += ["", "<b>Webhooks</b>"]
                for wh in chat_webhooks[:_TRIGGER_LIST_CAP]:
                    last = _format_trigger_relative(get_last_fired("webhook", wh.id))
                    lines.append(
                        f"<code>{wh.id}</code> · <code>{wh.path}</code> · "
                        f"auth=<i>{wh.auth}</i> · "
                        f"proj=<i>{_truncate_field(wh.project)}</i> · "
                        f"eng=<i>{_truncate_field(wh.engine)}</i> · "
                        f"{_trigger_run_option_segs(wh, default_tz)}"
                        f"last <i>{last}</i>"
                    )
                overflow = len(chat_webhooks) - _TRIGGER_LIST_CAP
                if overflow > 0:
                    lines.append(
                        f"…and {overflow} more (see <code>untether.toml</code>)"
                    )

    lines += ["", _learn_more("webhooks-and-cron")]

    buttons: list[list[dict[str, str]]] = []
    if has_any:
        if is_paused:
            buttons.append(
                [
                    {
                        "text": "▶️ Resume triggers",
                        "callback_data": "config:tg:resume",
                    }
                ]
            )
        else:
            buttons.append(
                [
                    {
                        "text": "⏸ Pause triggers",
                        "callback_data": "config:tg:pause",
                    }
                ]
            )
    buttons.append([{"text": "← Back", "callback_data": "config:home"}])

    await _respond(ctx, "\n".join(lines), buttons)


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------

_PAGES: dict[str, object] = {
    "pm": _page_planmode,
    "vb": _page_verbose,
    "ag": _page_engine,
    "tr": _page_trigger,
    "fu": _page_followup,
    "tg": _page_triggers,
    "md": _page_model,
    "rs": _page_reasoning,
    "aq": _page_ask_questions,
    "dp": _page_diff_preview,
    "cu": _page_cost_usage,
    "rl": _page_resume_line,
    "il": _page_info_line,
    "ab": _page_about,
    "loop": _page_loop,
    "gt": _page_agy_gate,
    "ws": _page_web_search,
}

# ---------------------------------------------------------------------------
# Who may change settings (#1042)
# ---------------------------------------------------------------------------
#
# In a group, the text commands that change a chat's settings (`/model set`,
# `/reasoning set`, `/agent set`, `/listen`, bare `/steer` / `/queue`) need a
# Telegram admin. `/config` changes the same settings and more, so every
# action that changes something goes through the same admin-or-private check.
# Opening the menu, moving between pages and reading a page stay open to any
# allowlisted member.
#
# This is the one classification both entry paths consult — a button tap and a
# typed `/config <page>:<action>` — via ``ConfigCommand.admin_gate``, which the
# dispatch calls before the backend runs (and before a tap's early toast).
#
# Rule: an action on a page is a change unless it is listed in
# ``_OPEN_ACTIONS``. The explicit ``_MUTATING_ACTIONS`` table exists so that
# ``tests/test_config_admin_gate.py`` can prove every action a page handler
# branches on has been looked at; an action added to a handler without an
# entry here fails that test, and is refused to non-admins in the meantime.

ConfigActionKind = Literal["open", "mutating"]

_ON_OFF_CLR = frozenset({"on", "off", "clr"})

_MUTATING_ACTIONS: dict[str, frozenset[str]] = {
    # Permission / approval mode for every engine, incl. Antigravity Full
    # access (`agf`) and Ask me (`aga`, #980).
    "pm": frozenset(
        {
            *_PM_MODES,
            *_CODEX_PM_MODES,
            *_GEMINI_AM_MODES,
            *agy_mode.ANTIGRAVITY_PM_ACTIONS,
            "ro",
            "clr",
            "agc",  # #1060: the Antigravity page's own Clear override
            "cxc",  # #1155: the Codex page's own Clear override
        }
    ),
    "vb": _ON_OFF_CLR,
    "tr": frozenset({"all", "men", "clr"}),
    "fu": frozenset({"q", "s", "clr"}),
    # Pause / resume stops or restarts every cron and webhook on the host,
    # not only this chat's.
    "tg": frozenset({"pause", "resume"}),
    # #512: a pick (``_MD_PICK_RE``) isn't listed anywhere, so it's a change.
    "md": frozenset({"clr"}),
    "rs": frozenset({*_RS_ACTIONS, "clr"}),
    "aq": _ON_OFF_CLR,
    "dp": _ON_OFF_CLR,
    # API cost, subscription usage, budget, Stop at limit.
    "cu": frozenset(
        f"{prefix}_{act}" for prefix in ("ac", "su", "bg", "bc") for act in _ON_OFF_CLR
    ),
    "rl": _ON_OFF_CLR,
    "il": _ON_OFF_CLR,
    "ab": frozenset(),
    # #980: read-only status; Re-check (`rc`) is in _OPEN_ACTIONS. #1032:
    # Revoke trust (`rv`) removes this chat's Ask me trust record.
    "gt": frozenset({"rv"}),
    "loop": _ON_OFF_CLR,
    "ws": frozenset({"def", "live", "off"}),  # #423
}

# Pages whose action is a runtime value (Engine & model: an engine id, plus
# `clr` / `md_clr`), so every action on them is a change.
_DYNAMIC_ACTION_PAGES: frozenset[str] = frozenset({"ag"})

# Actions that only read or navigate (most pages are opened with no action).
_OPEN_ACTIONS: dict[str, frozenset[str]] = {
    # #980: re-runs agy's own zero-token `-p /hooks` listing for this chat's
    # project; changes no setting and writes nothing (REVIEW-2 m3).
    "gt": frozenset({"rc"}),
    # #512: re-reads OpenCode's model list. The picker's own pages are open
    # too, by pattern (``classify_config_action``).
    "md": frozenset({"re"}),
}

CONFIG_ADMIN_GATE = SETTINGS_ADMIN_GATE

_TOAST_LABELS: dict[str, dict[str, str]] = {
    "pm": {
        "on": "Permission mode: on (plan)",
        "off": "Permission mode: off (acceptEdits)",
        "pa": "Permission mode: plan-auto",
        "auto": "Permission mode: auto",
        "clr": "Permission mode: cleared",
        "fa": "Approval policy: full auto",
        "ya": "Approval mode: full access",
        "ae": "Approval mode: edit files",
        "ro": "Approval mode: read-only",
        "safe": "Approval policy: safe",
        "ask": "Approval policy: ask me",  # #421
        "aw": "Approval policy: ask before writes",
        "rev": "Approval policy: auto-review",
        "cxc": "Approval policy: cleared",  # #1155
        "plan": "Approval policy: plan first",  # #965
        # #558: Antigravity. #1037 / #1060 / #980 (R3-3): a
        # conversation keeps the agent it started with, so a switch
        # across Workspace / Plan first ↔ Ask me / Full access
        # needs /new.
        "agw": agy_mode.WORKSPACE_TOAST,
        "agf": agy_mode.FULL_ACCESS_TOAST,
        "agc": agy_mode.CLEARED_TOAST,
        "aga": agy_mode.ASK_TOAST,
        "agp": agy_mode.PLAN_FIRST_TOAST,
    },
    "vb": {
        "on": "Verbose: on",
        "off": "Verbose: off",
        "clr": "Verbose: cleared",
    },
    "ag": {"clr": "Engine: cleared", "md_clr": "Model: cleared"},
    "tr": {
        "all": "Listen: all",
        "men": "Listen: mentions",
        "clr": "Listen: cleared",
    },
    "fu": {
        "q": "Follow-up: queue",
        "s": "Follow-up: steer",
        "clr": "Follow-up: cleared",
    },
    "tg": {
        "pause": "⏸ Triggers paused",
        "resume": "▶️ Triggers resumed",
    },
    "md": {"clr": "Model: cleared"},
    "rs": {
        "low": "Reasoning: low",
        "med": "Reasoning: medium",
        "hi": "Reasoning: high",
        "xhi": "Reasoning: xhigh",
        "max": "Reasoning: max",
        "ult": "Reasoning: ultra",
        "per": "Reasoning: persistent",
        "off": "Reasoning: off",
        "mini": "Reasoning: minimal",
        "clr": "Reasoning: cleared",
    },
    "aq": {
        "on": "Ask mode: on",
        "off": "Ask mode: off",
        "clr": "Ask mode: cleared",
    },
    "dp": {
        "on": "Diff preview: on",
        "off": "Diff preview: off",
        "clr": "Diff preview: cleared",
    },
    "cu": {
        "ac_on": "API cost: on",
        "ac_off": "API cost: off",
        "ac_clr": "API cost: cleared",
        "su_on": "Sub usage: on",
        "su_off": "Sub usage: off",
        "su_clr": "Sub usage: cleared",
        "bg_on": "Budget: on",
        "bg_off": "Budget: off",
        "bg_clr": "Budget: cleared",
        "bc_on": f"{_STOP_AT_LIMIT}: on",
        "bc_off": f"{_STOP_AT_LIMIT}: off",
        "bc_clr": f"{_STOP_AT_LIMIT}: cleared",
    },
    "rl": {
        "on": "Resume line: on",
        "off": "Resume line: off",
        "clr": "Resume line: cleared",
    },
    "il": {
        "on": "Info line: on",
        "off": "Info line: off",
        "clr": "Info line: cleared",
    },
    "loop": {
        "on": "🔁 Loop mode: on",
        "off": "🔁 Loop mode: off",
        "clr": "🔁 Loop mode: cleared",
    },
    "ws": {
        "def": "Web search: Codex default",
        "live": "Web search: live",
        "off": "Web search: off",
    },
}

# #1281: pages whose change depends on live state (the chat's engine, which
# engines can run, whether any triggers exist). A tap on them is answered
# after the handler ran, with the toast for what it actually did, so a stale
# button never announces a change it didn't make.
# #1700: `rs` too, since the model's own levels decide. #512: `md` too, since
# a picked index may belong to an old list.
_LATE_ANSWER_PAGES: frozenset[str] = frozenset({"pm", "ag", "tg", "rs", "md"})
_STALE_TOAST = "Out of date, nothing changed. Reopen /config."
# callback query id -> toast; popped by the dispatch when it answers.
_LATE_TOASTS: dict[str, str] = {}

# #1281: the actions each engine's permission page offers as buttons.
_PM_PAGE_ACTIONS: dict[str, frozenset[str]] = {
    "claude": frozenset({*_PM_MODES, "clr"}),
    "codex": frozenset({*_CODEX_PM_MODES, "cxc"}),
    "antigravity": frozenset({*agy_mode.ANTIGRAVITY_PM_ACTIONS, "agc"}),
    "gemini": frozenset({*_GEMINI_AM_MODES, "ro", "clr"}),
}


def _pm_page_offers(engine: str, action: str, *, transport: str | None = None) -> bool:
    if engine == "codex" and transport != "app-server":
        return action in _CODEX_EXEC_PM_ACTIONS  # #421: exec's page has two
    return action in _PM_PAGE_ACTIONS.get(engine, frozenset())


def _set_late_toast(ctx: CommandContext, text: str) -> None:
    if ctx.callback_query_id is not None:
        _LATE_TOASTS[ctx.callback_query_id] = text


def parse_config_args(args_text: str) -> tuple[str | None, str | None]:
    """Split `/config` args (typed or callback data) into ``(page, action)``.

    ``""`` → ``(None, None)`` (home); ``"pm"`` and ``"pm:"`` → ``("pm", None)``;
    ``"pm:on"`` → ``("pm", "on")``. Used by both ``handle`` and
    ``classify_config_action`` so the gate judges exactly what runs.
    """
    args = args_text.strip()
    if not args:
        return None, None
    page, _, action = args.partition(":")
    return page, action or None


def classify_config_action(args_text: str) -> ConfigActionKind:
    """Whether a `/config` invocation changes a setting or only shows a page."""
    page, action = parse_config_args(args_text)
    if action is None or page not in _PAGES:
        # Home, a page with no action, or an unknown page (which renders home).
        return "open"
    if action in _OPEN_ACTIONS.get(page, frozenset()):
        return "open"
    if page == "md" and _MD_VIEW_RE.fullmatch(action):
        return "open"
    return "mutating"


class ConfigCommand:
    """Inline settings menu with navigable sub-pages."""

    id = "config"
    description = "Interactive settings menu"
    answer_early = True

    @staticmethod
    def defers_answer(args_text: str) -> bool:
        """#1281: answer a change on a state-dependent page after ``handle``."""
        page, _ = parse_config_args(args_text)
        return (
            page in _LATE_ANSWER_PAGES
            and classify_config_action(args_text) == "mutating"
        )

    @staticmethod
    def pop_late_toast(owner: str) -> str | None:
        return _LATE_TOASTS.pop(owner, None)

    @staticmethod
    def early_answer_toast(
        args_text: str, *, channel_id: int | None = None
    ) -> str | None:
        """Return a confirmation toast for toggle actions, None for navigation.

        ``channel_id`` is accepted for the shared hook signature (#715);
        this toast is derived from the callback data alone.
        """
        parts = args_text.split(":")
        if len(parts) < 2:
            return None  # Home page navigation
        page = parts[0]
        action = parts[1] if len(parts) > 1 else None
        if action is None:
            return None  # Sub-page navigation only
        page_labels = _TOAST_LABELS.get(page, {})
        if action in page_labels:
            return page_labels[action]
        if page == "ag" and action != "clr":
            return f"Engine: {action}"
        return None

    @staticmethod
    def admin_gate(args_text: str) -> AdminGate | None:
        """#1042: a settings change needs a group admin; navigation does not.

        The dispatch calls this for taps and typed actions alike and runs the
        admin-or-private check when it returns a gate.
        """
        if classify_config_action(args_text) == "mutating":
            # #1589: pause / resume reaches every trigger on the host.
            if parse_config_args(args_text)[0] == "tg":
                return HOST_SETTINGS_ADMIN_GATE
            return CONFIG_ADMIN_GATE
        return None

    async def handle(self, ctx: CommandContext) -> CommandResult | None:
        page, action = parse_config_args(ctx.args_text)

        if page is None or page == "home":
            await _page_home(ctx)
            return None

        handler = _PAGES.get(page)
        if handler is None:
            await _page_home(ctx)
            return None

        await handler(ctx, action)
        return None


BACKEND: CommandBackend = ConfigCommand()
