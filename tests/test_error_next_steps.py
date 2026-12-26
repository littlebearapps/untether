"""#1196 slice A: every error hint names a next step; no internal names leak.

The table test is the guard for new hints: a hint that only describes the
problem ("the engine will retry automatically") fails it. A bare "retry"
doesn't count as a next step — it doesn't say who retries, or how.
"""

from __future__ import annotations

import ast
import pathlib
import re

import pytest

from tests.telegram_fakes import FakeTransport
from untether import error_hints as eh
from untether import runner_bridge as rb
from untether.markdown import MarkdownPresenter
from untether.runner_bridge import ExecBridgeConfig, IncomingMessage, handle_message
from untether.runners.mock import ErrorReturn, Raise, ScriptRunner
from untether.utils.error_display import (
    NO_CONFIG_PATH,
    error_reply,
    redact_error_secrets,
)

NEXT_STEP_RE = re.compile(
    r"/(?:new|config|usage|model|reasoning|cancel|auth|export)\b"
    r"|\bsend\b|\breply here\b|\btry again\b|\btry resuming\b|\bwait\b|\brun `"
    r"|\b(?:update|upgrade|switch|set|add|remove|report|rephras\w*|check"
    r"|free up|increase|raise|choose|pick|split|resume|sign in)\b",
    re.IGNORECASE,
)


def _all_hints() -> list[str]:
    hints = {hint for _, hint in eh._HINT_PATTERNS}
    hints |= set(eh.CODEX_ERROR_INFO_HINTS.values())
    hints |= {
        eh.SESSION_NOT_LOADED_HINT,
        eh.SESSION_NOT_FOUND_HINT,
        eh.FALLBACK_HINT,
        eh._needs_effort_hint("--model m requires --effort (available: low, high)"),
        eh._needs_effort_hint("--model m requires --effort"),
        eh._claude_logged_out_hint(),
        eh.codex_error_info_hint("usageLimitExceeded", 1_900_000_000) or "",
        rb._STALE_RESUME_HINT,
        rb._SESSION_NOT_LOADED_CLEARED_HINT,
        rb._SESSION_NOT_FOUND_CLEARED_HINT,
        rb._FINAL_UNCONFIRMED_NOTICE,
        rb._FINAL_FAILED_NOTICE,
        rb._RAM_HOLD_TEXT,
        rb._AUTO_CANCEL_NOTICE,
        rb._STUCK_AFTER_TOOL_RESULT_NOTICE,
    }
    return sorted(hints)


@pytest.mark.parametrize("hint", _all_hints())
def test_every_hint_names_a_next_step(hint: str) -> None:
    assert NEXT_STEP_RE.search(hint), hint


def test_bare_retry_is_not_a_next_step() -> None:
    assert not NEXT_STEP_RE.search(
        "Rate limited \N{EM DASH} the engine will retry automatically."
    )


# ── error_hints fixes ────────────────────────────────────────────────────────


def test_session_not_found_points_to_new() -> None:
    hint = eh.get_error_hint("Session not found for the given ID")
    assert hint == eh.SESSION_NOT_FOUND_HINT
    assert "/new" in hint
    assert "--session" not in hint


@pytest.mark.parametrize("text", ["429 rate limit exceeded", "Too Many Requests"])
def test_rate_limit_says_wait_then_send_again(text: str) -> None:
    hint = eh.get_error_hint(text)
    assert hint is not None
    assert "automatically" not in hint
    assert "wait" in hint.lower()
    assert "send your message again" in hint


def test_connection_refused_names_an_action() -> None:
    hint = eh.get_error_hint("Connection refused on port 8080")
    assert hint is not None
    assert "running" in hint.lower()
    assert "send your message again" in hint


def test_not_signed_in_says_how_to_sign_in() -> None:
    from untether.runners.antigravity import AUTH_TEXT

    hint = eh.get_error_hint(AUTH_TEXT)
    assert hint is not None
    assert "`agy`" in hint


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("Claude Code run failed (error_max_turns)", "max_turns"),
        ("Claude Code run failed (error_max_budget_usd)", "max_budget_usd"),
    ],
)
def test_claude_limit_subtypes_have_hints(text: str, key: str) -> None:
    hint = eh.get_error_hint(text)
    assert hint is not None
    assert key in hint
    assert NEXT_STEP_RE.search(hint)


# ── internal names ───────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_format_error_never_shows_the_class_name() -> None:
    assert "RuntimeError" not in rb._format_error(RuntimeError())
    assert "ValueError" not in rb._format_error(ExceptionGroup("", [ValueError()]))


@pytest.mark.parametrize(
    "notice", [rb._AUTO_CANCEL_NOTICE, rb._STUCK_AFTER_TOOL_RESULT_NOTICE]
)
def test_auto_cancel_notices_hide_reason_codes(notice: str) -> None:
    assert notice.startswith("\N{WARNING SIGN}")
    assert "Auto-cancelled" in notice
    for internal in ("max_warnings", "tool_result", "#322", "untether#", "("):
        assert internal not in notice


def test_codex_quota_error_hides_the_class_name() -> None:
    from untether.telegram.commands.usage import _codex_error_line

    line = _codex_error_line(ValueError("bad frame"))
    assert "ValueError" not in line
    assert "bad frame" not in line
    assert "/usage" in line


def test_error_reply_sanitises_and_names_the_next_step() -> None:
    text = error_reply(
        RuntimeError("failed at /home/someone/project/x: api_key=sk-abc123"),
        "Check the project, then send your message again.",
    )
    assert text.startswith("\N{CROSS MARK} ")
    assert "/home/someone" not in text
    assert "sk-abc123" not in text
    assert text.endswith("Check the project, then send your message again.")


def test_no_config_path_names_the_file_and_the_fix() -> None:
    assert "untether.toml" in NO_CONFIG_PATH
    assert NEXT_STEP_RE.search(NO_CONFIG_PATH) or "Restart" in NO_CONFIG_PATH


# ── the bridge's cards ───────────────────────────────────────────────────────


async def _card_text(script: list[object]) -> str:
    transport = FakeTransport()
    runner = ScriptRunner(script, engine="codex", resume_value="sess-1196")
    cfg = ExecBridgeConfig(
        transport=transport, presenter=MarkdownPresenter(), final_notify=True
    )
    await handle_message(
        cfg,
        runner=runner,
        incoming=IncomingMessage(channel_id=123, message_id=10, text="hi"),
        resume_token=None,
    )
    calls = [*transport.send_calls, *transport.edit_calls]
    assert calls
    return "\n".join(call["message"].text for call in calls)


@pytest.mark.anyio
async def test_final_card_without_a_hint_gets_the_fallback() -> None:
    text = await _card_text(
        [ErrorReturn(error="engine exploded", usage={"num_turns": 1})]
    )
    assert "engine exploded" in text
    assert eh.FALLBACK_HINT in text


@pytest.mark.anyio
async def test_final_card_with_a_hint_has_no_fallback() -> None:
    text = await _card_text(
        [ErrorReturn(error="429 rate limit exceeded", usage={"num_turns": 1})]
    )
    assert eh.FALLBACK_HINT not in text


@pytest.mark.anyio
async def test_runner_exception_card_gets_the_fallback() -> None:
    text = await _card_text([Raise(RuntimeError())])
    assert eh.FALLBACK_HINT in text
    assert "RuntimeError" not in text


@pytest.mark.anyio
async def test_final_card_masks_credential_shaped_tokens() -> None:
    text = await _card_text(
        [
            ErrorReturn(
                error=(
                    "request failed: Authorization: Bearer abcdef0123456789xyz"
                    " key sk-ant-api03-SECRETSECRETSECRET"
                ),
                usage={"num_turns": 1},
            )
        ]
    )
    assert "request failed" in text
    assert "abcdef0123456789xyz" not in text
    assert "SECRETSECRETSECRET" not in text


@pytest.mark.anyio
async def test_deliberate_stop_gets_no_fallback() -> None:
    text = await _card_text(
        [ErrorReturn(error="Stopped: tell Codex", usage={"user_stopped": True})]
    )
    assert eh.FALLBACK_HINT not in text


def test_marker_exemption_needs_the_whole_value() -> None:
    assert (
        redact_error_secrets("password=actual-secret[REDACTED]") == "password=[secret]"
    )
    assert redact_error_secrets("token=[REDACTED]") == "token=[REDACTED]"


def test_error_reply_keep_paths_keeps_the_directory() -> None:
    exc = RuntimeError("/srv/p/.worktrees/x exists but is not a git worktree")
    text = error_reply(exc, "Fix it.", keep_paths=True)
    assert "/srv/p/.worktrees/x" in text
    assert "[path]" in error_reply(exc, "Fix it.")


# ── #1439: part 2 ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw",
    [
        "codex exec failed (rc=1).\nsession: abc",
        "pi failed (rc=2).",
        "Codex turn failed",
        "Codex turn interrupted",
        "codex app-server sent an unreadable turn/start result",
        "pi run error",
        "pi run aborted",
        "pi finished without an agent_end event",
        "pi exited cleanly (rc=0) but produced no events \N{EM DASH} likely a"
        " startup/early-exit failure.",
        "antigravity ended with status WAITING",
        "agy reported a model/agent error (UNAVAILABLE, retryable=true; rc=1).",
        "agy reported a model/agent error (INVALID, retryable=false; rc=1).",
        # The fleet sample's most frequent raw errors with no hint of their own.
        "You've hit your weekly limit \N{MIDDLE DOT} resets 8am (Australia/x)",
        "You've hit your session limit \N{MIDDLE DOT} resets 5:30pm (Australia/x)",
        "You've reached your Fable limit. Switch to another model, or manage"
        " usage credits at claude.ai/settings, to continue.",
        "API Error: Stream idle timeout - partial response received",
        "API Error: Overloaded",
        "The 'gpt-x' model is not supported when using Codex with a ChatGPT account.",
    ],
)
def test_runner_built_errors_get_their_own_hint(raw: str) -> None:
    """#1439: runner-built wording that used to reach a card with only the
    generic fallback now carries a hint that says what happened."""
    hint = eh.get_error_hint(raw)
    assert hint is not None, raw
    assert hint != eh.FALLBACK_HINT
    assert NEXT_STEP_RE.search(hint)


def test_signal_exit_outranks_the_generic_rc_hint() -> None:
    hint = eh.get_error_hint("claude failed (rc=137).") or ""
    assert "out of memory" in hint


def test_a_stderr_line_outranks_the_generic_rc_hint() -> None:
    hint = eh.get_error_hint("codex exec failed (rc=1).\n429 rate limit exceeded")
    assert hint is not None and "Rate limited" in hint


def test_resume_matchers_still_match_the_raw_strings() -> None:
    """The raw texts the resume auto-clear reads are unchanged (#1439 added
    hints, it didn't reword them)."""
    for raw in (
        "codex exec finished but no session_id/thread_id was captured",
        "pi exited cleanly (rc=0) but produced no events; the session may have"
        " failed to load on resume.",
        "That Antigravity conversation no longer exists (antigravity"
        " conversation not found)",
    ):
        assert rb._RESUME_FAILURE_RE.search(raw), raw


def _explained_texts() -> list[str]:
    from untether.runners import antigravity as agy
    from untether.utils import engine_argv

    return sorted(
        {
            *agy._KILL_TEXT.values(),
            agy.PERMISSION_UNCONFIRMED_TEXT,
            agy.PRINT_TIMEOUT_TEXT,
            agy.COMPACT_UNCONFIRMED_TEXT,
            agy.INVALID_MODEL_TEXT,
            agy.INVALID_CONVERSATION_TEXT,
            engine_argv.INVALID_MODEL_TEXT,
            engine_argv.INVALID_RESUME_TEXT,
        }
    )


@pytest.mark.parametrize("text", _explained_texts())
def test_runner_written_errors_name_a_next_step(text: str) -> None:
    """Texts the bridge shows without the fallback must carry their own."""
    assert NEXT_STEP_RE.search(text) or "isn't affected" in text, text


def test_opencode_permission_rejection_is_explained() -> None:
    from untether.runner import ERROR_EXPLAINED_KEY
    from untether.runners.opencode import (
        OpenCodeStreamState,
        _permission_rejected_completed,
    )

    state = OpenCodeStreamState(
        permission_rejected=True, rejected_permission="external_directory"
    )
    done = _permission_rejected_completed(state, resume=None, usage={"cost": 1})
    assert done is not None
    assert done.usage == {"cost": 1, ERROR_EXPLAINED_KEY: True}


@pytest.mark.anyio
async def test_opencode_permission_card_has_no_send_again() -> None:
    """#1439 comment: the auto-rejection already names the opencode.json
    rule; resending is rejected the same way."""
    from untether.runner import ERROR_EXPLAINED_KEY

    msg = (
        "OpenCode needed permission for external_directory, and `opencode run`"
        " rejects permission requests automatically, so that tool call did not"
        " run. To allow it, add a rule to the `permission` settings in the"
        " project's `opencode.json`."
    )
    text = await _card_text(
        [ErrorReturn(error=msg, answer=msg, usage={ERROR_EXPLAINED_KEY: True})]
    )
    assert "opencode.json" in text
    assert eh.FALLBACK_HINT not in text
    assert "Send your message again" not in text


@pytest.mark.anyio
async def test_refused_model_card_leads_with_its_own_text() -> None:
    """#1439 comment (AG-12e): a pre-spawn refusal's own 🛑 text is the
    whole next step \N{EM DASH} no generic retry line ahead of it."""
    from untether.runner import PRESPAWN_BLOCKED_KEY
    from untether.runners.antigravity import INVALID_ARGUMENT_BLOCK, INVALID_MODEL_TEXT

    text = await _card_text(
        [
            ErrorReturn(
                error=INVALID_MODEL_TEXT,
                usage={PRESPAWN_BLOCKED_KEY: INVALID_ARGUMENT_BLOCK},
            )
        ]
    )
    assert "That model id isn't valid" in text
    assert eh.FALLBACK_HINT not in text
    assert "\N{ELECTRIC LIGHT BULB}" not in text


@pytest.mark.anyio
async def test_unexplained_error_still_gets_the_fallback() -> None:
    text = await _card_text(
        [ErrorReturn(error="something odd", usage={"error_explained": False})]
    )
    assert eh.FALLBACK_HINT in text


@pytest.mark.anyio
async def test_runner_exception_card_masks_credential_tokens() -> None:
    text = await _card_text(
        [Raise(RuntimeError("boom: Authorization: Bearer abcdef0123456789xyz"))]
    )
    assert "boom" in text
    assert "abcdef0123456789xyz" not in text


# ── #1439: lint-style scan of the notices themselves ─────────────────────────

_SRC = pathlib.Path(rb.__file__).parent
_SCANNED = [
    _SRC / "runner_bridge.py",
    _SRC / "telegram" / "loop.py",
    _SRC / "budget_gate.py",
    _SRC / "config_reload_notification.py",
    *sorted((_SRC / "telegram" / "commands").glob("*.py")),
    *sorted((_SRC / "triggers").glob("*.py")),
]
_SIGNS = ("\N{CROSS MARK}", "\N{WARNING SIGN}", "\N{OCTAGONAL SIGN}")
# A help link is a next step too.
_NOTICE_NEXT_STEP_RE = re.compile(
    rf"{NEXT_STEP_RE.pattern}|\bfix\b|https://", re.IGNORECASE
)
# Notices that are information, not an error (nothing for the user to do), or
# whose next step is filled in at run time. Matched on the literal's start.
_INFO_NOTICES = (
    # Automatic recovery: Untether already started the fresh session.
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} The previous session had to be"
    " terminated",
    # The usage text that follows is the next step.
    "\N{CROSS MARK} couldn't parse /at.",
    # Nothing the user can change: /at needs a numeric chat id.
    "\N{CROSS MARK} /at is only supported in integer-id chats",
    # A status line after a /cancel, not an error.
    "\N{CROSS MARK} cancelled ",
    # A deprecation note: the new name is the next step.
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} `/trigger` is now `/listen`",
    # The 💡 hint after it is built at run time and names the next step.
    "\N{WARNING SIGN} Restart timed out",
    # #1822: always followed by ``_OUTDATED_NEWER`` or ``_OUTDATED_NONE``.
    "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} The plan you approved wasn't"
    " carried out",
)


def _literal(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            v.value if isinstance(v, ast.Constant) else "{}" for v in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _literal(node.left), _literal(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _notice_values(tree: ast.AST) -> list[ast.AST]:
    """A message's whole text: a ``text=`` argument, or a value assigned to a
    ``*text`` / ``*label`` / ``*notice`` name. Headlines built in pieces (the
    next step in a later paragraph) are left to the behaviour tests."""
    values: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            values += [kw.value for kw in node.keywords if kw.arg == "text"]
        elif isinstance(node, ast.Assign):
            names = [t.id.lower() for t in node.targets if isinstance(t, ast.Name)]
            if any(n.endswith(("text", "label", "notice")) for n in names):
                values.append(node.value)
    return values


def _notices() -> list[tuple[str, int, str]]:
    found: list[tuple[str, int, str]] = []
    for path in _SCANNED:
        for node in _notice_values(ast.parse(path.read_text())):
            text = _literal(node)
            if text is None:
                continue
            head = text.lstrip()
            if not head.startswith(_SIGNS):
                continue
            body = head.lstrip("".join(_SIGNS) + "\N{VARIATION SELECTOR-16} ")
            if not re.search(r"[A-Za-z]", body.replace("{}", "")):
                continue  # the text is filled in at run time
            found.append((path.name, node.lineno, text))
    return found


def test_the_scan_finds_notices() -> None:
    assert len(_notices()) > 20


@pytest.mark.parametrize(("where", "line", "text"), _notices())
def test_every_notice_names_a_next_step(where: str, line: int, text: str) -> None:
    """#1439: a ❌ / ⚠️ / 🛑 notice in the bridge, the commands or the
    trigger code names what to do (or is a listed information notice)."""
    if text.lstrip().startswith(_INFO_NOTICES):
        return
    assert _NOTICE_NEXT_STEP_RE.search(text), f"{where}:{line}: {text!r}"


# ── #1439: trigger notices ───────────────────────────────────────────────────


def _trigger_notices() -> list[str]:
    from untether import budget_gate
    from untether import config_reload_notification as crn

    hint = "run `systemctl --user restart untether`"
    return [
        budget_gate.run_stop_text(("trigger_turns", 4.0, 3.0)),
        budget_gate.run_stop_text(("trigger_budget", 0.12, 0.10)),
        crn.format_restart_required_notice(
            path="untether.toml", restart_keys=["bot_token"], restart_hint=hint
        ),
        crn.format_trigger_block_failure_notice(
            "bad", phase="startup", running=False, restart_hint=hint
        ),
        crn.format_trigger_block_failure_notice(
            "bad", phase="reload", running=True, restart_hint=hint
        ),
        crn.format_webhook_server_refused_notice(
            ["hook"], exposed=True, restart_hint=hint
        ),
        crn.format_config_permissions_notice(
            {"chmod 600 untether.toml": "`untether.toml`, which holds a secret"}
        ),
    ]


@pytest.mark.parametrize("text", _trigger_notices())
def test_trigger_notices_name_a_next_step(text: str) -> None:
    assert _NOTICE_NEXT_STEP_RE.search(text), text
    assert "#" not in text.split("\n", 1)[0], text
