"""Command backend for headless Codex re-authentication via Telegram.

Only Codex supports device auth (codex login --device-auth). For other
engines, run their login command directly in the terminal.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import os
import re
import shutil
from pathlib import Path

from ...commands import CommandBackend, CommandContext, CommandResult
from ...logging import get_logger
from ...transport import RenderedMessage
from ...utils.env_policy import apply_run_env
from .overrides import AdminGate

logger = get_logger(__name__)

# ANSI escape sequence pattern
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")

# Device code extraction patterns (codex login --device-auth output)
_URL_RE = re.compile(r"(https?://\S+)")
_CODE_RE = re.compile(r"([A-Z0-9]{4,6}-[A-Z0-9]{4,6})")

_AUTH_TIMEOUT_SECONDS = 960  # 16 minutes

# Only Codex supports device auth. Claude Code has an open feature request
# (anthropics/claude-code#22992) but no implementation. OpenCode and Pi
# use API key env vars for headless operation.
_CODEX_CLI = "codex"
_CODEX_AUTH_ARGS = ["codex", "login", "--device-auth"]

_auth_running = False

# #1582: the login is host-wide (one ~/.codex for every chat), and whoever
# redeems the device code first owns it.
_AUTH_ADMIN_GATE = AdminGate(
    missing_sender="cannot verify sender for /auth.",
    failed_member="failed to verify permissions for /auth.",
    denied="/auth codex is restricted to group admins.",
    host_wide=True,  # #1589: admin_user_ids, when set, decides in every chat
)
_PRIVATE_ONLY_TEXT = (
    "\U0001f512 /auth codex posts a sign-in code, so run it in a private chat"
    " with the bot."
)


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences from text."""
    return _ANSI_RE.sub("", text)


def parse_device_code(text: str) -> tuple[str | None, str | None]:
    """Extract verification URL and device code from auth output.

    Returns (url, code) tuple — either may be None.
    """
    clean = strip_ansi(text)
    url_match = _URL_RE.search(clean)
    code_match = _CODE_RE.search(clean)
    return (
        url_match.group(1) if url_match else None,
        code_match.group(1) if code_match else None,
    )


def _is_private_chat(ctx: CommandContext) -> bool:
    """Telegram's chat type when the message carries it, else the id's sign
    (only users have positive chat ids)."""
    raw = ctx.message.raw if isinstance(ctx.message.raw, dict) else {}
    chat = raw.get("chat")
    chat_type = chat.get("type") if isinstance(chat, dict) else None
    if isinstance(chat_type, str):
        return chat_type == "private"
    return int(ctx.message.channel_id) > 0


def codex_cli_available() -> bool:
    """Check if the codex CLI is installed."""
    return shutil.which(_CODEX_CLI) is not None


# #1655: `codex login --device-auth` (0.174.0, 0.177.3) deletes auth.json about a second
# after it starts, before the new sign-in exists, and the CLI has no login mode
# that keeps the old one. So /auth asks first, and keeps a private copy to put
# back when the flow ends without a new login.
_REPLACE_LOGIN_TEXT = (
    "⚠️ Codex is already signed in on this host. A new sign-in"
    " replaces it for every chat and instance that shares this Codex login,"
    " and Codex signs the host out as soon as the flow starts. Untether keeps"
    " a copy and puts it back if the new sign-in doesn't finish.\n\n"
    "Send /auth codex confirm to go ahead."
)


async def _codex_logged_in(env: dict[str, str] | None) -> bool:
    """`codex login status` exits 0 only when a login exists (0.174.0, 0.177.3)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            _CODEX_CLI,
            "login",
            "status",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            stdin=asyncio.subprocess.DEVNULL,
            env=env,
        )
    except OSError:
        return True  # can't tell: ask before replacing anything
    try:
        return await asyncio.wait_for(proc.wait(), timeout=10) == 0
    except TimeoutError:
        proc.kill()
        return True


def _auth_paths(env: dict[str, str] | None) -> tuple[Path, Path]:
    home = (env or os.environ).get("CODEX_HOME") or Path.home() / ".codex"
    auth = Path(home).expanduser() / "auth.json"
    return auth, auth.with_name("auth.json.untether-backup")


def _backup_auth(auth: Path, backup: Path) -> bool:
    """Copy *auth* to a new 0600 *backup*; never logs the contents."""
    try:
        data = auth.read_bytes()
    except FileNotFoundError:
        return False
    fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    logger.info("auth.codex_login_backed_up")
    return True


def _restore_auth(auth: Path, backup: Path) -> None:
    try:
        os.replace(backup, auth)
    except FileNotFoundError:
        return  # another instance sharing this CODEX_HOME already put it back
    logger.warning("auth.codex_login_restored")


def _recover_stale_backup(auth: Path, backup: Path) -> None:
    """A backup left by a flow the bot never finished (restart, crash)."""
    if not backup.exists():
        return
    if auth.exists():
        backup.unlink()  # the abandoned flow signed in after all
    else:
        _restore_auth(auth, backup)


class AuthCommand:
    """Command backend for headless Codex re-authentication."""

    id = "auth"
    description = "Re-authenticate Codex (device auth)"

    @staticmethod
    def admin_gate(args_text: str) -> AdminGate | None:
        """#1582: run by the dispatch before ``handle``; the help text stays open."""
        first = args_text.split(maxsplit=1)[0].lower() if args_text.strip() else ""
        return _AUTH_ADMIN_GATE if first == "codex" else None

    async def handle(self, ctx: CommandContext) -> CommandResult:
        global _auth_running

        args = ctx.args
        engine = args[0].lower() if args else ""

        # Only codex is supported
        if engine != "codex":
            return CommandResult(
                text=(
                    "<b>/auth codex</b> \u2014 re-authenticate Codex via device code\n\n"
                    "Only Codex supports remote device auth.\n"
                    "For other engines, run their login command "
                    "directly in the terminal."
                ),
                parse_mode="HTML",
            )

        if not _is_private_chat(ctx):
            return CommandResult(text=_PRIVATE_ONLY_TEXT)

        # Check CLI availability
        if not codex_cli_available():
            return CommandResult(
                text=(
                    "\u274c <code>codex</code> not found in PATH \u2014 check"
                    " that the Codex CLI is installed on the host."
                ),
                parse_mode="HTML",
            )

        # Concurrent guard
        if _auth_running:
            return CommandResult(
                text=(
                    "\u26a0\ufe0f Auth already in progress \u2014 finish that"
                    " sign-in, or wait for it to time out."
                )
            )

        from ...runners.codex import codex_child_env

        _auth_running = True
        env = apply_run_env(codex_child_env(), None)
        auth_file, backup = _auth_paths(env)
        backed_up = False
        rc: int | None = None
        try:
            _recover_stale_backup(auth_file, backup)
            confirmed = len(args) > 1 and args[1].lower() == "confirm"
            if not confirmed and await _codex_logged_in(env):
                return CommandResult(text=_REPLACE_LOGIN_TEXT)

            backed_up = _backup_auth(auth_file, backup)
            await ctx.executor.send("\U0001f510 Starting Codex device auth\u2026")

            proc = await asyncio.create_subprocess_exec(
                *_CODEX_AUTH_ARGS,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                stdin=asyncio.subprocess.DEVNULL,
                env=env,
            )

            output_lines: list[str] = []
            url: str | None = None
            code: str | None = None

            try:
                assert proc.stdout is not None
                while True:
                    try:
                        line_bytes = await asyncio.wait_for(
                            proc.stdout.readline(),
                            timeout=_AUTH_TIMEOUT_SECONDS,
                        )
                    except TimeoutError:
                        logger.warning(
                            "auth.timeout", timeout_seconds=_AUTH_TIMEOUT_SECONDS
                        )
                        proc.kill()
                        return CommandResult(
                            text=f"\u23f0 Auth timed out after {_AUTH_TIMEOUT_SECONDS // 60} minutes"
                        )

                    if not line_bytes:
                        break

                    line = strip_ansi(
                        line_bytes.decode("utf-8", errors="replace").rstrip()
                    )
                    output_lines.append(line)

                    # Try to extract device code
                    if url is None or code is None:
                        found_url, found_code = parse_device_code(line)
                        if found_url:
                            url = found_url
                        if found_code:
                            code = found_code

                        # Send device code message with security warning
                        if url and code:
                            await ctx.executor.send(
                                RenderedMessage(
                                    text=(
                                        f"\U0001f517 Open this link and sign in:\n"
                                        f"{html.escape(url, quote=False)}\n\n"
                                        f"\U0001f511 Enter this one-time code:\n"
                                        f"<code>{html.escape(code, quote=False)}</code>\n\n"
                                        f"\u26a0\ufe0f <b>Security:</b> Device codes are a "
                                        f"common phishing target. Never share this code "
                                        f"with anyone. It expires in 15 minutes."
                                    ),
                                    extra={"parse_mode": "HTML"},
                                )
                            )

                rc = await proc.wait()

            except BaseException:  # cancellation too: no login left running
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                raise

            if rc == 0:
                return CommandResult(text="\u2705 Codex auth completed successfully")
            else:
                excerpt = "\n".join(output_lines[-5:]) if output_lines else "no output"
                # #199: subprocess output is placed verbatim inside HTML <pre>
                # tags — escape &, <, > so a crafted error message can't inject
                # Telegram entities (`<b>`, `<a href=...>` etc).
                safe_excerpt = html.escape(excerpt)
                return CommandResult(
                    text=(
                        f"\u274c Codex auth failed (exit code {rc}). Send"
                        " /auth to try again.\n"
                        f"<pre>{safe_excerpt}</pre>"
                    ),
                    parse_mode="HTML",
                )

        finally:
            if backed_up:
                if rc == 0:
                    backup.unlink(missing_ok=True)
                else:
                    _restore_auth(auth_file, backup)
            _auth_running = False


BACKEND: CommandBackend = AuthCommand()
