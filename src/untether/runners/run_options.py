from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class EngineRunOptions:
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
    # #289 — per-chat /loop and ScheduleWakeup observation toggle.  ``None``
    # means "follow global ``[loop] enabled``"; True/False is an explicit
    # per-chat override set via ``/config → 🔁 Loop mode``.
    loop_enabled: bool | None = None
    # #416 — a stored reasoning level the engine no longer allows, dropped by
    # ``drop_unsupported_reasoning`` at resolution time. Only carries the
    # dropped value to the executor's one-line note; runners never read it.
    ignored_reasoning: str | None = None
    # #835 — the trigger source (``cron:<id>`` / ``webhook:<id>``) when nobody
    # is present to answer a Telegram prompt. Claude denies every request
    # that would wait for a tap; other runners ignore it. Part of the options
    # equality on purpose: a human reply into a still-live cron process is not
    # written into it (``options_changed``) but resumes in an attended one.
    unattended_trigger: str | None = None
    # #558 (08 §10, REVIEW M3): the trigger's *own* ``permission_mode`` (a
    # cron's), set beside ``permission_mode`` by ``_apply_trigger_overrides``.
    # By the time options reach a runner, a cron's own ``"full"`` and one
    # inherited from the chat or TOML look identical; only the agy runner
    # reads this, so unattended runs never inherit Full access.
    trigger_permission_mode: str | None = None
    # #1701: ``trigger_permission_mode`` came from ``[triggers]
    # webhook_defaults = "strict"``, not from the webhook. Only read by
    # ``permission_mode_source`` (the 🔒 footer's hint).
    strict_webhook_mode: bool = False
    # #1118: a trigger's own Claude allowlist; replaces the engine-wide
    # `allowed_tools` for that run (``()`` = send no ``--allowedTools``).
    # ``None`` keeps the engine config. Only ClaudeRunner reads it.
    allowed_tools: tuple[str, ...] | None = None
    # #1121: a trigger's own Claude Code agent (``--agent=<name>``) for that
    # run only. Only ClaudeRunner reads it.
    agent: str | None = None
    # #423: Codex's `web_search` per chat — True = "live", False = "disabled",
    # None = Codex's own config (default "cached"). Only the Codex runners
    # read it.
    web_search: bool | None = None
    # #1125: a trigger's run budgets. Claude passes ``--max-turns`` /
    # ``--max-budget-usd`` (per query) and the bridge checks both across a
    # live session's turns; Antigravity maps ``max_elapsed_s`` to
    # ``--print-timeout``; the bridge enforces it for every engine.
    max_turns: int | None = None
    max_budget_usd: float | None = None
    max_elapsed_s: int | None = None


def steer_options_match(
    spawned: EngineRunOptions | None, wanted: EngineRunOptions | None
) -> bool:
    """#1824: whether a message that would run with *wanted* may join a turn
    already running with *spawned*. A run with its own options (a trigger's, an
    approved plan's) is compared on its permission mode only."""
    if spawned is not None and (
        spawned.unattended_trigger is not None
        or spawned.trigger_permission_mode is not None
    ):
        return spawned.permission_mode == (wanted.permission_mode if wanted else None)
    return spawned == wanted


# Permission modes the Claude Code CLI accepts for ``--permission-mode``.
#
# Derived from **CLI 2.1.228** (verified on lba-1, 2026-08-12) by reading
# ``claude --help`` and then spawn-probing every value.  Two quirks the help
# text alone would get wrong (#742):
#
#   * ``manual`` is a documented *alias* for ``default`` (CLI v2.1.200+).
#     ``--help`` lists ``manual`` in place of ``default``, but the binary
#     accepts both — a probe of ``--permission-mode default`` exits 0.
#   * an unknown value exits 1 with commander's "Allowed choices are ..."
#     usage error, which ``tests/test_claude_permission_modes.py`` parses to
#     detect drift automatically.
#
# Semantics (docs.claude.com "Choose a permission mode", read 2026-08-12):
#   default / manual  — reads only; everything else prompts
#   acceptEdits       — reads, in-scope file edits, common filesystem commands
#   plan              — research only; edits blocked until the plan is approved
#   auto              — classifier-gated; approves routine work, hard-denies
#                       exfiltration.  Becomes the CLI default for new Pro/Max/
#                       Team sessions on 2026-08-14
#   dontAsk           — auto-denies anything that would prompt; only
#                       pre-approved tools run
#   bypassPermissions — skips all checks
CLAUDE_CLI_PERMISSION_MODES: frozenset[str] = frozenset(
    {
        "default",
        "manual",
        "plan",
        "auto",
        "acceptEdits",
        "dontAsk",
        "bypassPermissions",
    }
)

# Untether-only sugar: CLI ``plan`` **plus** auto-approval of the
# ``ExitPlanMode`` control request, so a plan-mode run never stalls waiting
# for a Telegram tap.  Spelled ``auto`` before 0.35.5rc8, which shadowed the
# CLI's own ``auto`` mode and made it unreachable (#741).
CLAUDE_PLAN_AUTO_MODE = "plan-auto"

# The pre-0.35.5rc8 spelling of :data:`CLAUDE_PLAN_AUTO_MODE`.  Still present
# in ``chat_prefs.json`` on deployed hosts; rewritten there exactly once, at
# first load, by ``ChatPrefsStore._migrate_permission_modes_locked``.  The
# one-shot guard matters: after the rename a user can legitimately *choose*
# ``auto`` from ``/planmode`` or ``/config``, so a per-read rewrite would make
# the CLI's own mode unreachable through the UI.  In TOML-authored config the
# value is NOT rewritten — it now means the CLI's own ``auto``.
# ``build_runtime_spec`` logs one aggregated
# ``claude.permission_mode.auto_semantics_changed`` WARN at startup, and again
# whenever a config reload changes the set of affected entries (engine config
# and crons); see ``untether.permission_audit`` (#751).  Sunset: 0.37.0 (#947).
LEGACY_CLAUDE_PLAN_AUTO_MODE = "auto"

# Canonical per-engine permission_mode value sets. Used by trigger config
# validators and by the Claude engine-config loader to reject typos at parse
# time, while staying forward-compatible for engines not yet listed (the
# validator accepts any non-empty string for those).
# Extending this dict requires auditing the runner to ensure each value maps to
# a defined CLI / protocol outcome — see issues #331 (Codex + Gemini completion)
# and #332 (full cross-engine extension). Last audited 2026-10-11 for
# ``antigravity`` (#558, agy 1.3.3): every value below maps to a defined
# outcome in ``runners/antigravity.py`` (``_effective_mode``).
#
# Antigravity (D21, D37): ``workspace`` = agy's ``--mode=accept-edits``
# (without it headless agy refuses file writes inside the project),
# ``full`` = ``--dangerously-skip-permissions``; ``plan`` = agy's own
# ``--mode=plan`` under the no-shell agent, approved by a Workspace resume
# (#981); ``ask`` (#980) runs with the bypass flag on agy's default agent only
# when Untether's approval gate is ready for the project, and the gate then
# answers every tool. Anything less refuses the run before spawn with what to
# fix, never a silent downgrade (``decide_antigravity_mode``).
# ``accept-edits`` is not an Untether value: it is what Workspace already
# passes to agy. Unknown
# stored values fail **closed** to Workspace — unlike Codex, whose unknown
# mode fails open (``codex.py``).
ANTIGRAVITY_PERMISSION_MODES: frozenset[str] = frozenset(
    {"workspace", "ask", "plan", "full"}
)

# Codex tiers (#421, #963): exec runs Full auto (``auto``, stored as None by
# /config) or Safe; app-server adds three that prompt (Ask me, Ask before
# writes, Auto-review) and Plan first (``plan`` / ``plan-auto``, #965). An
# app-server-only mode on exec is refused before spawn
# (``runners/codex.py``); an unknown stored mode fails closed to
# read-only on app-server and open on exec (webhooks: safe, #1142).
CODEX_PERMISSION_MODES_EXEC: frozenset[str] = frozenset({"auto", "safe"})
CODEX_APP_SERVER_ONLY_MODES: frozenset[str] = frozenset(
    {"ask", "ask-writes", "review", "plan", "plan-auto"}
)
CODEX_PLAN_MODES: frozenset[str] = frozenset({"plan", "plan-auto"})
CODEX_PERMISSION_MODES_APP_SERVER: frozenset[str] = (
    CODEX_PERMISSION_MODES_EXEC | CODEX_APP_SERVER_ONLY_MODES
)

VALID_PERMISSION_MODES_BY_ENGINE: dict[str, frozenset[str]] = {
    "claude": CLAUDE_CLI_PERMISSION_MODES | {CLAUDE_PLAN_AUTO_MODE},
    "antigravity": ANTIGRAVITY_PERMISSION_MODES,
    "codex": CODEX_PERMISSION_MODES_APP_SERVER,
}


# #1869: what a run may do without a tap in each mode, by what the mode comes down
# to (``real_permission_mode``). One is stricter than another if it allows only
# part of it; when each allows something the other doesn't, neither is:
# - Claude: a classifier judges each action in ``auto`` and may let through what
#   ``plan-auto`` would ask about (a protected file). ``plan-auto`` approves its
#   own plan and then runs anything routine, unjudged. ``dontAsk`` runs what the
#   allowlist names, whatever it does.
# - Codex: Auto-review can let a run out of the sandbox. Full auto never leaves
#   it, but the sandbox is the user's own setting, full access included.
# - Antigravity: Workspace edits files unasked and has no shell. Ask me asks, but
#   a command allowed for the session runs unasked.
PERMISSION_MODE_ALLOWS: dict[str, dict[str, frozenset[str]]] = {
    engine: {mode: frozenset(allowed.split()) for mode, allowed in modes.items()}
    for engine, modes in {
        "claude": {
            "plan": "",
            "reads": "read",  # dontAsk with only read tools: the rest is denied
            "default": "read ask",
            "acceptEdits": "read ask edit",
            "auto": "read ask edit judged",
            "plan-auto": "read ask edit planned",
            "bash": "read ask edit listed",  # dontAsk with Bash in the allowlist
            "some tools": "own-list",  # dontAsk with another allowlist
            # No mode: Claude's own settings decide, and may allow nearly all.
            "unset": "read ask edit judged planned listed own-list",
            "bypassPermissions": "read ask edit judged planned listed own-list all",
        },
        "codex": {
            "safe": "",
            "plan": "ask",
            "ask-writes": "ask act",
            "plan-auto": "ask act edit",
            "ask": "ask act edit unplanned",
            "review": "ask act edit unplanned leave-sandbox",
            "auto": "ask act edit unplanned own-sandbox",
        },
        "antigravity": {
            "plan": "",
            "ask": "granted-shell",
            "workspace": "edit",
            "full": "granted-shell edit all",
        },
    }.items()
}
_CLAUDE_READ_TOOLS = frozenset({"Read", "Grep", "Glob", "LS", "NotebookRead"})


def real_permission_mode(engine: str, mode: str | None, runner: Any) -> str:
    """#1869: what a stored *mode* (None: none is set) comes down to with this
    runner's config: a name in ``PERMISSION_MODE_ALLOWS``, or one Untether
    doesn't know."""
    if engine == "claude":
        if getattr(runner, "dangerously_skip_permissions", False) is True:
            return "bypassPermissions"
        mode = mode or getattr(runner, "permission_mode", None)
        if mode != "dontAsk":
            return "default" if mode == "manual" else mode or "unset"
        tools = getattr(runner, "allowed_tools", None) or ()
        if "Bash" in tools:
            return "bash"
        return "reads" if _CLAUDE_READ_TOOLS.issuperset(tools) else "some tools"
    if engine == "codex":
        if mode is None or mode in CODEX_PERMISSION_MODES_APP_SERVER:
            return mode or "auto"
        # An unknown mode: open on exec, read-only on app-server.
        return "safe" if getattr(runner, "transport", "") == "app-server" else "auto"
    if engine == "antigravity":
        mode = mode or getattr(runner, "default_permission_mode", None)
        return mode if mode in ANTIGRAVITY_PERMISSION_MODES else "workspace"
    return mode or ""


def _allows_less(engine: str, mode: str, than: str) -> bool:
    known = PERMISSION_MODE_ALLOWS[engine]
    # An unknown mode compares with nothing but the strictest.
    return known.get(mode, frozenset({mode})) < known.get(than, frozenset({than}))


def held_mode(
    engine: str, arrival: str | None, current: str | None, runner: Any
) -> str | None:
    """#1869: the mode for a message sent in *arrival* that starts while
    *current* is set (None: none is): the stricter of the two, or plan mode if
    neither is."""
    was = real_permission_mode(engine, arrival, runner)
    now = real_permission_mode(engine, current, runner)
    if (
        was == now
        or engine not in PERMISSION_MODE_ALLOWS
        or _allows_less(engine, now, was)
    ):
        return current
    return arrival if _allows_less(engine, was, now) else "plan"


def stricter_than(
    engine: str, current: str | None, mode: str | None, runner: Any
) -> str | None:
    """What *current* comes down to, unless it allows all that *mode* does (None)."""
    now = real_permission_mode(engine, current, runner)
    was = real_permission_mode(engine, mode, runner)
    return None if now == was or _allows_less(engine, was, now) else now


def overrules_plan_auto(engine: str, current: str | None, runner: Any) -> str | None:
    """#1874: what the chat's *current* mode comes down to, unless a plan may
    still be approved by itself in it (None): plan-auto, a mode that allows all
    of it, or Claude's ``auto``, where no plan is ever put to anybody."""
    # Codex spells plan-auto the same.
    now = stricter_than(engine, current, CLAUDE_PLAN_AUTO_MODE, runner)
    return None if (engine, now) == ("claude", "auto") else now


def claude_cli_permission_mode(mode: str | None) -> str | None:
    """Map an Untether permission mode onto the value the CLI accepts.

    Only :data:`CLAUDE_PLAN_AUTO_MODE` is Untether-invented; every other value
    is a genuine CLI mode and passes through untouched.  Before #741 this
    function's job was done inline by ``"plan" if mode == "auto" else mode``,
    which silently swallowed the CLI's own ``auto``.
    """
    if mode is None:
        return None
    if mode == CLAUDE_PLAN_AUTO_MODE:
        return "plan"
    return mode


def is_claude_plan_auto(mode: str | None) -> bool:
    """True when *mode* arms Untether's ExitPlanMode rubber stamp.

    Deliberately false for the CLI's ``auto``: that mode has no plan gate to
    rubber-stamp, and conflating the two is the bug #741 fixes.
    """
    return mode == CLAUDE_PLAN_AUTO_MODE


# Modes whose stated purpose is to ask the user before acting.  Untether must
# neither pre-approve their tools at stage 5 (``--allowedTools``) nor
# blanket-approve their stage-6 ``canUseTool`` requests (#749).
_CLAUDE_PROMPTING_MODES: frozenset[str] = frozenset(
    {"default", "manual", "acceptEdits"}
)


def is_claude_prompting_mode(mode: str | None) -> bool:
    """True when *mode* promises the user a permission prompt (#749).

    Enumerated rather than derived, so adding a CLI mode is a deliberate
    classification rather than an accident of a predicate.  Membership drives
    two things: whether ``--allowedTools`` is sent, and whether the control
    handler gates every tool or only ``ExitPlanMode``/``AskUserQuestion``.

    ``plan`` and ``plan-auto`` are **False** despite plan mode being
    interactive.  Probe G (2026-08-13, CLI 2.1.228) showed plan mode blocks a
    ``Write`` *internally* — the file was never created and no ``can_use_tool``
    ever surfaced — so it does not need Untether's gate to be safe.  Probes H/I
    showed the opposite: dropping the allowlist there turns every ``Read`` into
    a stage-6 round-trip Untether approves anyway.  Gating plan mode would buy
    no safety and cost an approval button per tool in the fleet's most-used
    mode.  See docs/findings/2026-08-13-claude-permission-modes.md.
    **Probe G no longer holds on CLI 2.1.285**: plan mode raises a
    ``can_use_tool`` (``decision_reason_type: "mode"``) for a non-plan-file
    ``Write`` instead of blocking it (2026-09-30 findings, #383, §Q3a). Plan
    stays non-prompting here; since #882 stage 6 routes ``mode`` requests and
    no-reason non-research tools in plan to buttons
    (``runners/claude.py`` ``_autonomous_ask_reason``).

    ``auto``, ``dontAsk`` and ``bypassPermissions`` are False because each
    resolves permissions elsewhere: ``auto`` at the stage-4 classifier,
    ``dontAsk`` by auto-denying, ``bypassPermissions`` by skipping checks.

    ``None`` (no mode configured) is False — that run takes the legacy ``-p``
    path with no control channel at all, so no stage-6 request can arrive.
    """
    return mode in _CLAUDE_PROMPTING_MODES


# #1142: the mode a Claude webhook runs in instead of an inherited bypass.
# Read by `ClaudeRunner` and the #1145 webhook audit.
CLAUDE_WEBHOOK_BYPASS_FALLBACK_MODE = "default"


def permission_mode_source(options: EngineRunOptions | None) -> str:
    """#1159: where a run's permission mode came from, for the unattended
    footer's hint.

    ``"strict_defaults"`` — ``[triggers] webhook_defaults = "strict"`` chose it
    for a webhook that sets none (#1701);
    ``"trigger"`` — the trigger's own ``permission_mode`` (a cron's);
    ``"chat"`` — the chat/topic preference (``/planmode``, ``/config``);
    ``"engine_config"`` — neither, so the engine's ``untether.toml`` section
    (or its built-in default). ``_apply_trigger_overrides`` writes a trigger's
    own mode into ``permission_mode`` too, so ``trigger_permission_mode`` is
    checked first.
    """
    if options is not None and options.trigger_permission_mode is not None:
        return "strict_defaults" if options.strict_webhook_mode else "trigger"
    if options is not None and options.permission_mode is not None:
        return "chat"
    return "engine_config"


def claude_sends_allowed_tools(mode: str | None, *, explicit: bool) -> bool:
    """True when a Claude run in *mode* sends ``--allowedTools`` (#749).

    The implicit default allowlist is dropped in prompting modes, so it can't
    pre-approve the tools those modes exist to ask about; an explicit
    ``[engines.claude] allowed_tools`` is the user's choice and is sent in
    every mode. ``ClaudeRunner._build_args`` and the #1145 webhook audit both
    use this, so the warning can't drift from what the runner does.
    """
    return explicit or not is_claude_prompting_mode(mode)


def claude_implicit_allowed_tools(mode: str | None, tools: list[str]) -> list[str]:
    """The part of the implicit default allowlist a run in *mode* sends (#1577).

    In ``auto`` only ``Read`` is kept: when the CLI can't honour ``auto``
    (``permissions.disableAutoMode``, an unsupported model or gateway) it runs
    ``default`` with the allow rules still loaded, so ``Bash``/``Edit``/``Write``
    would run with no card (live probe, CLI 2.1.346). On a supported model the
    classifier decides those anyway (#751 probe P2), so nothing is lost.
    """
    if mode == "auto":
        return [tool for tool in tools if tool == "Read"]
    return tools


# Modes in which an unattended run (cron / webhook) stops and waits for a
# Telegram tap nobody is there to give (#751): the prompting modes wait for a
# tool approval, and ``plan`` waits for the ``ExitPlanMode`` approval, which
# is never auto-approved.  ``plan-auto`` is excluded on purpose — its whole
# point is that the plan gate is rubber-stamped.  Derived from
# ``_CLAUDE_PROMPTING_MODES`` so the two cannot drift silently.
CLAUDE_TAP_REQUIRED_MODES: frozenset[str] = _CLAUDE_PROMPTING_MODES | {"plan"}


def claude_tap_waits_for(mode: str | None) -> str | None:
    """What an unattended run in *mode* would wait for, or ``None`` (#751)."""
    if mode not in CLAUDE_TAP_REQUIRED_MODES:
        return None
    return "plan approval" if mode == "plan" else "tool approval"


def normalise_claude_cli_mode(mode: str | None) -> str | None:
    """The mode the CLI reports in ``system/init.permissionMode`` for *mode*.

    ``plan-auto`` → ``plan`` (Untether sugar) and ``manual`` → ``default``
    (a CLI alias: probe P1b, CLI 2.1.285 — ``--permission-mode manual``
    reports ``default``).  Every other value is returned unchanged, so a
    requested and a reported mode compare equal exactly when the CLI honoured
    the request (#751).
    """
    cli_mode = claude_cli_permission_mode(mode)
    if cli_mode == "manual":
        return "default"
    return cli_mode


_RUN_OPTIONS: ContextVar[EngineRunOptions | None] = ContextVar(
    "untether.engine_run_options", default=None
)


def get_run_options() -> EngineRunOptions | None:
    return _RUN_OPTIONS.get()


def set_run_options(options: EngineRunOptions | None) -> Token:
    return _RUN_OPTIONS.set(options)


def reset_run_options(token: Token) -> None:
    _RUN_OPTIONS.reset(token)


@contextmanager
def apply_run_options(options: EngineRunOptions | None) -> Iterator[None]:
    token = set_run_options(options)
    try:
        yield
    finally:
        reset_run_options(token)
