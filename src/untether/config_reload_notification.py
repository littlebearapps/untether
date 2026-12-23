"""Hot-reload notification formatting (#547 axis 2, #548).

When ``config_watch`` successfully applies a change to ``untether.toml``,
``handle_reload`` in ``telegram/loop.py`` uses these helpers to compose a
short Telegram message that:

1. Confirms the reload succeeded (closes the user's "did my edit work?"
   feedback loop without making them switch to ``journalctl``).
2. Frames "no restart needed" as the headline — the literal phrase agents
   will tokenise and remember, which addresses the recurring
   "edit-then-``systemctl restart``" pattern documented in #547. Restart
   reflex is trained-in; the explicit framing flips it back.

Three message shapes:

- :func:`format_hot_reload_only_notice` — every changed key was applied
  immediately. Headline: **No restart needed**.
- :func:`format_restart_required_notice` — every changed key requires a
  restart. Headline: **Restart required**.
- :func:`format_partial_reload_notice` — mixed (some applied, some
  restart-only). Headline: **Some keys need restart**.

The headline is deliberately bold-emphasised; downstream agents read these
messages in next-turn context and the framing materially changes whether
they reach for a service restart after editing config.

The "how to apply" clause comes from :mod:`untether.service_manager` (#927):
it names the unit/label of the instance that is actually running, or uses
generic wording when that can't be detected safely.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .triggers.settings import InvalidTrigger, StrictWebhookChange

__all__ = [
    "format_config_permissions_notice",
    "format_hot_reload_only_notice",
    "format_invalid_triggers_notice",
    "format_partial_reload_notice",
    "format_reload_notification",
    "format_restart_required_notice",
    "format_strict_webhook_changes_notice",
    "format_trigger_block_failure_notice",
    "format_webhook_server_refused_notice",
]

# #1117: trigger notices are rendered from markdown into entities (no parse
# mode), so a send can't fail on the ``_`` and ``*`` in validation messages.
# #1144: every user-supplied piece (ids, errors quoting a schedule) goes
# through :func:`_user_text`, so '99 99 * * *' never turns into italics.
_TRIGGER_ERROR_MAX_CHARS = 300


# Path display: strip the user's home prefix for compactness; absolute
# paths in chat are visually noisy and the user always knows which file
# was edited (there's only one ``untether.toml`` per instance).
def _short_path(path: Path | str) -> str:
    p = Path(path)
    try:
        return f"~/{p.relative_to(Path.home())}"
    except ValueError:
        return str(p)


def format_hot_reload_only_notice(
    *,
    path: Path | str,
    changed_keys: list[str],
) -> str:
    """Reload succeeded; all changes took effect immediately.

    Headline contains the literal phrase ``No restart needed`` so agents
    parsing this message in next-turn context don't reach for
    ``systemctl restart``.
    """
    keys_str = ", ".join(f"`{k}`" for k in sorted(set(changed_keys))) or "(no keys)"
    return (
        f"♻️ **Hot-reloaded `{_short_path(path)}`** — change took effect immediately.\n"
        f"**No restart needed.** Untether reloaded the file automatically.\n"
        f"Changed: {keys_str}"
    )


def _resolve_hint(restart_hint: str | None) -> str:
    if restart_hint is not None:
        return restart_hint
    from . import service_manager

    return service_manager.restart_hint()


def _reasons_str(restart_reasons: Sequence[str]) -> str:
    return "; ".join(dict.fromkeys(restart_reasons))


def format_restart_required_notice(
    *,
    path: Path | str,
    restart_keys: list[str],
    restart_hint: str | None = None,
    restart_reasons: Sequence[str] = (),
) -> str:
    """A key in the restart-only set was edited; manual action required.

    Headline contains the literal phrase ``Restart required``; restart-only
    keys are explicitly named so the agent can advise the user (or revert
    to a hot-reloadable equivalent).

    ``restart_reasons`` (#1146) are restarts no edited key explains (e.g.
    triggers that failed at start-up); they're named as reasons, never as
    a touched key.

    ``restart_hint`` defaults to :func:`untether.service_manager.restart_hint`
    (#927: names the running unit/label, generic wording otherwise).
    """
    hint = _resolve_hint(restart_hint)
    headline = f"⚠️ **Restart required for `{_short_path(path)}` change** — "
    if not restart_keys and restart_reasons:
        return f"{headline}{_reasons_str(restart_reasons)}.\nTo apply, {hint}."
    keys_str = ", ".join(f"`{k}`" for k in sorted(set(restart_keys))) or "(no keys)"
    text = (
        f"{headline}the edited key is in the restart-only set.\n"
        f"To apply, {hint} — or revert and use the hot-reloadable equivalent.\n"
        f"Restart-only keys touched: {keys_str}"
    )
    if restart_reasons:
        text += f"\nAlso needs a restart: {_reasons_str(restart_reasons)}"
    return text


def format_partial_reload_notice(
    *,
    path: Path | str,
    hot_keys: list[str],
    restart_keys: list[str],
    restart_hint: str | None = None,
    restart_reasons: Sequence[str] = (),
) -> str:
    """Mixed reload — some keys applied immediately, others need restart
    (a restart-only key, or a ``restart_reasons`` entry, #1146)."""
    hint = _resolve_hint(restart_hint)
    hot_str = ", ".join(f"`{k}`" for k in sorted(set(hot_keys))) or "(none)"
    if not restart_keys:
        return (
            f"♻️ **Partial reload of `{_short_path(path)}`** — the changed "
            f"keys applied immediately. **No restart needed for those.**\n"
            f"Applied now: {hot_str}\n"
            f"Still needs a restart: {_reasons_str(restart_reasons)}\n"
            f"To fix that, {hint} when ready."
        )
    restart_str = ", ".join(f"`{k}`" for k in sorted(set(restart_keys)))
    lines = [
        f"♻️ **Partial reload of `{_short_path(path)}`** — "
        f"{len(hot_keys)} of {len(hot_keys) + len(restart_keys)} keys "
        f"applied immediately. **No restart needed for those.**",
        f"Applied now: {hot_str}",
        f"Need restart to apply: {restart_str}",
    ]
    if restart_reasons:
        lines.append(f"Still needs a restart: {_reasons_str(restart_reasons)}")
    lines.append(
        f"To apply those, {hint} when ready (or revert the "
        f"restart-only keys to a hot-reloadable equivalent)."
    )
    return "\n".join(lines)


def format_reload_notification(
    *,
    path: Path | str,
    hot_keys: list[str],
    restart_keys: list[str],
    restart_hint: str | None = None,
    restart_reasons: Sequence[str] = (),
) -> str:
    """Dispatch to the right per-case helper based on what changed.

    Public entry point used by ``telegram/loop.py:handle_reload``.
    """
    has_hot = bool(hot_keys)
    has_restart = bool(restart_keys) or bool(restart_reasons)
    if has_restart and has_hot:
        return format_partial_reload_notice(
            path=path,
            hot_keys=hot_keys,
            restart_keys=restart_keys,
            restart_hint=restart_hint,
            restart_reasons=restart_reasons,
        )
    if has_restart:
        return format_restart_required_notice(
            path=path,
            restart_keys=restart_keys,
            restart_hint=restart_hint,
            restart_reasons=restart_reasons,
        )
    return format_hot_reload_only_notice(path=path, changed_keys=hot_keys)


def _clip(text: str, limit: int = _TRIGGER_ERROR_MAX_CHARS) -> str:
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


def _user_text(text: str) -> str:
    """#1144: a config id or error, made literal for the markdown renderer.

    Kept on one line (a newline could start a list or heading) and
    backslash-escaped, so ``*``, ``_`` and backticks show as typed."""
    from .background_status import escape_markdown

    return escape_markdown(" ".join(text.splitlines()))


def _id_text(text: str) -> str:
    """#1549: a config id as inline code. Code is never auto-linked, so a
    domain-shaped id (``incident-example.com``) can't become a tappable link
    to a domain nobody owns; escaped text could."""
    flat = " ".join(text.splitlines()).strip()
    if not flat:
        return _user_text(text)
    # A fence longer than any backtick run inside, padded when there is one.
    run = max((len(m) for m in re.findall(r"`+", flat)), default=0)
    fence, pad = "`" * (run + 1), " " if run else ""
    return f"{fence}{pad}{flat}{pad}{fence}"


def _error_text(error: str) -> str:
    return _user_text(_clip(error))


def _ids_text(ids: Sequence[str]) -> str:
    return ", ".join(_id_text(i) for i in sorted(ids))


def _invalid_lines(invalid: Sequence[InvalidTrigger]) -> list[str]:
    return [
        f"• {item.kind} {_id_text(item.trigger_id)}: {_error_text(item.error)}"
        for item in invalid
    ]


def _refusal_where(exposed: bool) -> str:
    return "on an exposed server" if exposed else "on a non-loopback host"


def _refusal_fix(exposed: bool) -> str:
    if exposed:
        return "remove exposed = true from [triggers.server]"
    return "set [triggers] allow_unauthenticated_webhooks = true (local demos only)"


def format_invalid_triggers_notice(
    invalid: Sequence[InvalidTrigger],
    *,
    phase: Literal["startup", "reload"],
    refused_webhook_ids: Sequence[str] = (),
    exposed: bool = False,
    running: bool = True,
    webhook_server_running: bool = True,
    restart_hint: str | None = None,
) -> str:
    """#1117: some ``[[triggers.*]]`` entries failed validation and were
    skipped; the rest are running. Plain text, secret-free (``error`` comes
    from ``format_trigger_error``).

    #1146: ``refused_webhook_ids`` are ``auth = "none"`` webhooks a reload
    dropped (``exposed``, or a non-loopback host). "…normally" is only said
    when the trigger runtime (``running``) and the webhook server
    (``webhook_server_running``) are really up; otherwise the notice says a
    restart is still needed.
    """
    refused = sorted(refused_webhook_ids)
    count = len(invalid) + len(refused)
    noun = "trigger" if count == 1 else "triggers"
    header = f"⚠️ Trigger config: {count} {noun} skipped"
    lines = [header if refused else f"{header} (invalid)", *_invalid_lines(invalid)]
    lines.extend(
        f'• webhook {_id_text(webhook_id)}: refused, auth = "none" isn\'t allowed '
        f"{_refusal_where(exposed)}"
        for webhook_id in refused
    )
    paragraphs = ["\n".join(lines)]
    others = "started" if phase == "startup" else "reloaded"
    if not running:
        paragraphs.append(
            "No triggers are running: they only start when Untether starts."
        )
    elif not webhook_server_running:
        paragraphs.append(
            f"Crons {others} normally, but the webhook server isn't running, "
            "so no webhooks are being served."
        )
    else:
        paragraphs.append(f"The other triggers {others} normally.")
    if running and (refused or any(item.kind == "webhook" for item in invalid)):
        paragraphs.append(
            "A skipped webhook is switched off: it refuses requests, and no "
            "earlier secret for it stays active."
        )
    fixes: list[str] = []
    if invalid:
        fixes.append("Fix the entry in untether.toml.")
    if refused:
        fixes.append(
            f"To serve a refused webhook, add auth to it or {_refusal_fix(exposed)}"
            # #1585: the live server keeps ``exposed`` until a restart.
            f"{' and restart' if exposed else ''}."
        )
    if running and webhook_server_running:
        fixes.append("With watch_config on, the saved fix applies without a restart.")
    elif running:
        # A reload can't start the webhook server that start-up refused.
        fixes.append(
            "A cron fix applies on save; to start the webhook server, "
            f"{_resolve_hint(restart_hint)}."
        )
    else:
        # Nothing starts on a reload, so the fix needs a restart too.
        fixes[-1] = (
            f"{fixes[-1].removesuffix('.')}, then {_resolve_hint(restart_hint)}."
        )
    paragraphs.append(" ".join(fixes))
    return "\n\n".join(paragraphs)


def format_webhook_server_refused_notice(
    refused_webhook_ids: Sequence[str],
    *,
    exposed: bool,
    invalid: Sequence[InvalidTrigger] = (),
    restart_hint: str | None = None,
) -> str:
    """#1146: at start-up an ``auth = "none"`` webhook (with ``exposed``, or
    on a non-loopback host) keeps the whole webhook server down, so even the
    webhooks with auth aren't served; crons still run. Skipped invalid
    entries are folded in so start-up sends one notice."""
    ids = _ids_text(refused_webhook_ids)
    paragraphs = [
        "⚠️ Webhook server not started: no webhooks are being served, not "
        "even ones with auth.\n"
        f'Refused: {ids} (auth = "none" isn\'t allowed {_refusal_where(exposed)})'
    ]
    if invalid:
        paragraphs.append(
            "\n".join(["Also skipped (invalid):", *_invalid_lines(invalid)])
        )
    has_invalid_cron = any(item.kind == "cron" for item in invalid)
    paragraphs.append(
        f"{'The other crons' if has_invalid_cron else 'Crons'} started normally."
    )
    fix = (
        f"To fix, add auth to those webhooks or {_refusal_fix(exposed)}, "
        f"then {_resolve_hint(restart_hint)}."
    )
    if invalid:
        fix += " Fix the skipped entries too."
    paragraphs.append(fix)
    return "\n\n".join(paragraphs)


def format_trigger_block_failure_notice(
    error: str,
    *,
    phase: Literal["startup", "reload"],
    running: bool,
    active_secret_webhook_ids: Sequence[str] = (),
    webhook_server_running: bool = True,
    restart_hint: str | None = None,
) -> str:
    """#1117: the whole ``[triggers]`` block failed (server settings,
    duplicate ids, unknown keys).

    At startup nothing runs. On reload the previous triggers keep running,
    and the notice says so explicitly when that leaves old webhook secrets
    active (a rotated, leaked secret would otherwise keep working silently).

    #1146: when start-up refused the webhook server
    (``webhook_server_running`` false), only the crons are still running and
    no webhook secret is being accepted, so neither is claimed.
    """
    if phase == "startup":
        return (
            "⚠️ Triggers failed to start: no crons or webhooks are running.\n"
            f"Error: {_error_text(error)}\n"
            f"Fix [triggers] in untether.toml, then {_resolve_hint(restart_hint)}."
        )
    if not running:
        # #1146: nothing started, so even a fixed config needs a restart.
        return (
            "⚠️ Trigger config is invalid: no crons or webhooks are running.\n"
            f"Error: {_error_text(error)}\n"
            f"Fix [triggers] in untether.toml, then {_resolve_hint(restart_hint)}."
        )
    if not webhook_server_running:
        # A reload can't start the webhook server that start-up refused.
        return (
            "⚠️ Trigger config reload failed: the previous crons are still "
            "running unchanged, but the webhook server isn't running, so no "
            f"webhooks are being served.\nError: {_error_text(error)}\n\n"
            "Fix [triggers] in untether.toml: a cron fix applies on save; "
            f"to start the webhook server, {_resolve_hint(restart_hint)}."
        )
    paragraphs = [
        "⚠️ Trigger config reload failed: the previous crons and webhooks "
        f"are still running unchanged.\nError: {_error_text(error)}",
    ]
    if active_secret_webhook_ids:
        ids = _ids_text(active_secret_webhook_ids)
        paragraphs.append(
            f"The old webhook secret is still active for: {ids}. If you were "
            "rotating a leaked secret, the old one keeps working until "
            "[triggers] is fixed."
        )
    paragraphs.append("Fix [triggers] in untether.toml; the fix applies on save.")
    return "\n\n".join(paragraphs)


def format_strict_webhook_changes_notice(
    changes: Sequence[StrictWebhookChange],
) -> str:
    """#1118: compat-mode webhooks that ``webhook_defaults = "strict"`` (the
    default from 0.37.0) would change. Plain text, secret-free."""
    from .triggers.settings import STRICT_WEBHOOK_DEFAULTS_RELEASE

    count = len(changes)
    noun = "webhook relies" if count == 1 else "webhooks rely"
    lines = [
        f"⚠️ Trigger safety: {count} {noun} on defaults that change in "
        f"{STRICT_WEBHOOK_DEFAULTS_RELEASE}"
    ]
    lines.extend(
        f"• webhook {_id_text(item.webhook_id)}: "
        + "; ".join(_user_text(change) for change in item.changes)
        for item in changes
    )
    return "\n\n".join(
        [
            "\n".join(lines),
            "These webhooks build their prompt from the request payload. "
            'With [triggers] webhook_defaults = "strict" they get the safe '
            "defaults above; nothing changes until you set it or upgrade.",
            "Give each webhook its own project, permission_mode (with engine) "
            'and allowed_tools, then set webhook_defaults = "strict" in '
            "untether.toml.",
        ]
    )


def format_trigger_cap_notice(source: str, limit: int, timezone: str | None) -> str:
    """#1568: a trigger's first skipped fire of the day. ``source`` is
    ``cron:<id>`` / ``webhook:<id>``."""
    noun = "run" if limit == 1 else "runs"
    return (
        f"⏸️ {_id_text(source)} reached its daily limit of {limit} {noun}. "
        "It won't run again until midnight "
        f"({_user_text(timezone or 'host time')}). To change this, edit "
        "`max_runs_per_day` in `untether.toml`."
    )


def format_config_permissions_notice(fixes: Mapping[str, str]) -> str:
    """#1219: the config (or a backup) holding a secret, or (#1595) the state
    files beside it, are readable by other local users. ``fixes`` is
    ``config_permission_fixes``'s ``{chmod command: what it fixes}``: names
    what was found (#1710) and the commands, never a secret."""
    from .markdown import HARD_BREAK

    # Hard breaks: the renderer reflows a soft break after a long line (#870).
    commands = HARD_BREAK.join(f"`{fix}`" for fix in fixes)
    found = HARD_BREAK.join(f"• {what}" for what in fixes.values())
    return "\n\n".join(
        [
            "⚠️ Config file permissions: other users on this host may be able "
            f"to read:{HARD_BREAK}{found}",
            f"To fix it, run:\n{commands}",
            "Untether keeps the files it writes private (0600). You can also "
            "move secrets out of the file: the bot token with "
            "UNTETHER__TRANSPORTS__TELEGRAM__BOT_TOKEN, webhook secrets with "
            "secret_env or secret_file.",
        ]
    )
