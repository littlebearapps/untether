"""Tests for /auth command backend."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from untether.telegram.commands.auth import (
    AuthCommand,
    parse_device_code,
    strip_ansi,
)
from untether.transport import MessageRef

# ── ANSI stripping ─────────────────────────────────────────────────────────


def test_strip_ansi_removes_sequences() -> None:
    assert strip_ansi("\x1b[32mhello\x1b[0m") == "hello"


def test_strip_ansi_preserves_clean_text() -> None:
    assert strip_ansi("no ansi here") == "no ansi here"


def test_strip_ansi_multiple_codes() -> None:
    assert strip_ansi("\x1b[1;34mblue\x1b[0m \x1b[31mred\x1b[0m") == "blue red"


# ── Device code parsing ───────────────────────────────────────────────────


def test_parse_device_code_both() -> None:
    text = "Visit https://auth.openai.com/codex/device and enter code: ABCD-1234"
    url, code = parse_device_code(text)
    assert url == "https://auth.openai.com/codex/device"
    assert code == "ABCD-1234"


def test_parse_device_code_with_ansi() -> None:
    text = "\x1b[1mVisit https://example.com/auth Code: WXYZ-5678\x1b[0m"
    url, code = parse_device_code(text)
    assert url == "https://example.com/auth"
    assert code == "WXYZ-5678"


def test_parse_device_code_real_codex_format() -> None:
    """Real codex output has 4-5 char codes on a separate line."""
    text = "   CS33-V5YT6"
    url, code = parse_device_code(text)
    assert code == "CS33-V5YT6"


def test_parse_device_code_no_match() -> None:
    url, code = parse_device_code("Logging in...")
    assert url is None
    assert code is None


def test_parse_device_code_url_only() -> None:
    url, code = parse_device_code("Visit https://auth.example.com/device")
    assert url == "https://auth.example.com/device"
    assert code is None


# ── Command backend ───────────────────────────────────────────────────────


def test_auth_command_id() -> None:
    cmd = AuthCommand()
    assert cmd.id == "auth"
    assert cmd.description


@pytest.mark.anyio
async def test_auth_no_args_shows_codex_info() -> None:
    from dataclasses import dataclass, field

    @dataclass
    class FakeCtx:
        command: str = "auth"
        text: str = "/auth"
        args_text: str = ""
        args: tuple = ()
        message = None
        reply_to = None
        reply_text = None
        config_path = None
        plugin_config: dict = field(default_factory=dict)
        runtime = None
        executor = None

    cmd = AuthCommand()
    result = await cmd.handle(FakeCtx())
    assert "/auth codex" in result.text
    assert "Only Codex" in result.text
    assert "terminal" in result.text


@pytest.mark.anyio
async def test_auth_non_codex_engine_shows_info() -> None:
    from dataclasses import dataclass, field

    @dataclass
    class FakeCtx:
        command: str = "auth"
        text: str = "/auth foobar"
        args_text: str = "foobar"
        args: tuple = ("foobar",)
        message = None
        reply_to = None
        reply_text = None
        config_path = None
        plugin_config: dict = field(default_factory=dict)
        runtime = None
        executor = None

    cmd = AuthCommand()
    result = await cmd.handle(FakeCtx())
    assert "Only Codex" in result.text


@pytest.mark.anyio
async def test_auth_cli_not_found() -> None:
    from dataclasses import dataclass, field

    @dataclass
    class FakeCtx:
        command: str = "auth"
        text: str = "/auth codex"
        args_text: str = "codex"
        args: tuple = ("codex",)
        message = MessageRef(channel_id=7, message_id=1)
        reply_to = None
        reply_text = None
        config_path = None
        plugin_config: dict = field(default_factory=dict)
        runtime = None
        executor = None

    cmd = AuthCommand()
    with patch("untether.telegram.commands.auth.shutil.which", return_value=None):
        result = await cmd.handle(FakeCtx())
    assert "not found" in result.text


@pytest.mark.anyio
async def test_auth_concurrent_guard() -> None:
    from dataclasses import dataclass, field

    import untether.telegram.commands.auth as auth_mod

    @dataclass
    class FakeCtx:
        command: str = "auth"
        text: str = "/auth codex"
        args_text: str = "codex"
        args: tuple = ("codex",)
        message = MessageRef(channel_id=7, message_id=1)
        reply_to = None
        reply_text = None
        config_path = None
        plugin_config: dict = field(default_factory=dict)
        runtime = None
        executor = None

    cmd = AuthCommand()
    old_value = auth_mod._auth_running
    auth_mod._auth_running = True
    try:
        with patch(
            "untether.telegram.commands.auth.shutil.which",
            return_value="/usr/bin/codex",
        ):
            result = await cmd.handle(FakeCtx())
        assert "already in progress" in result.text
    finally:
        auth_mod._auth_running = old_value


# ── #1582: private chats only, admin gate, filtered env ──────────────────


def _auth_ctx(chat_type: str, chat_id: int):
    from untether.commands import CommandContext
    from untether.transport import MessageRef

    class _Executor:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send(self, message, **_kwargs):
            self.sent.append(message)

    raw = {"chat": {"id": chat_id, "type": chat_type}}
    return CommandContext(
        command="auth",
        text="/auth codex",
        args_text="codex",
        args=("codex",),
        message=MessageRef(channel_id=chat_id, message_id=1, raw=raw, sender_id=7),
        reply_to=None,
        reply_text=None,
        config_path=None,
        plugin_config={},
        runtime=None,  # type: ignore[arg-type]
        executor=_Executor(),  # type: ignore[arg-type]
    )


@pytest.mark.anyio
@pytest.mark.parametrize("chat_type", ["group", "supergroup"])
async def test_auth_codex_refused_outside_private_chat(chat_type: str) -> None:
    """#1582: the device code must never be posted into a group."""
    ctx = _auth_ctx(chat_type, -100123)
    with (
        patch(
            "untether.telegram.commands.auth.shutil.which",
            return_value="/usr/bin/codex",
        ),
        patch(
            "untether.telegram.commands.auth.asyncio.create_subprocess_exec"
        ) as spawn,
    ):
        result = await AuthCommand().handle(ctx)
    spawn.assert_not_called()
    assert "private chat" in result.text
    assert ctx.executor.sent == []


@pytest.mark.anyio
async def test_auth_codex_login_gets_filtered_env(monkeypatch) -> None:
    """#1582: the login process gets the Codex allowlisted env, not ours."""
    import asyncio

    monkeypatch.setenv("FAKE_SERVICE_SECRET_1582", "fake-not-a-secret")
    monkeypatch.setenv("UNTETHER__TRANSPORTS__TELEGRAM__BOT_TOKEN", "fake")
    monkeypatch.setenv("CODEX_HOME", "/tmp/fake-codex-home")
    captured: dict = {}

    class _Proc:
        stdout = asyncio.StreamReader()

        async def wait(self) -> int:
            return 0

    _Proc.stdout.feed_eof()

    async def fake_spawn(*args, **kwargs):
        captured.update(kwargs)
        return _Proc()

    ctx = _auth_ctx("private", 7)
    with (
        patch(
            "untether.telegram.commands.auth.shutil.which",
            return_value="/usr/bin/codex",
        ),
        patch(
            "untether.telegram.commands.auth.asyncio.create_subprocess_exec",
            side_effect=fake_spawn,
        ),
    ):
        result = await AuthCommand().handle(ctx)
    assert "completed" in result.text
    names = set(captured["env"])  # names only: never print env values
    assert "CODEX_HOME" in names
    assert "FAKE_SERVICE_SECRET_1582" not in names
    assert "UNTETHER__TRANSPORTS__TELEGRAM__BOT_TOKEN" not in names


def test_auth_admin_gate_only_for_codex() -> None:
    """#1582: `/auth codex` needs a group admin; the help text doesn't."""
    assert AuthCommand.admin_gate("codex") is not None
    assert AuthCommand.admin_gate("CODEX") is not None
    assert AuthCommand.admin_gate("") is None
    assert AuthCommand.admin_gate("claude") is None


@pytest.mark.anyio
@pytest.mark.parametrize("cli", ["claude", "codex"])
async def test_1582_stats_auth_probes_get_filtered_env(monkeypatch, cli: str) -> None:
    """Review follow-up: `/stats` auth probes (`claude auth status`, `codex
    login status`) get the filtered env too, not Untether's whole env."""
    from untether.telegram.commands import stats as stats_mod

    monkeypatch.setenv("FAKE_SERVICE_SECRET_1582", "fake-not-a-secret")
    monkeypatch.setenv("UNTETHER__TRANSPORTS__TELEGRAM__BOT_TOKEN", "fake")
    monkeypatch.setenv("CODEX_HOME", "/tmp/fake-codex-home")
    captured: dict = {}

    class _Proc:
        async def communicate(self):
            return b"ok", None

    async def fake_spawn(*args, **kwargs):
        captured.update(kwargs)
        return _Proc()

    monkeypatch.setattr(stats_mod.shutil, "which", lambda _cli: f"/usr/bin/{_cli}")
    monkeypatch.setattr(stats_mod.asyncio, "create_subprocess_exec", fake_spawn)

    assert await stats_mod._check_engine_auth(cli, [cli, "status"]) == "ok"
    names = set(captured["env"])  # names only: never print env values
    assert "FAKE_SERVICE_SECRET_1582" not in names
    assert "UNTETHER__TRANSPORTS__TELEGRAM__BOT_TOKEN" not in names
    assert ("CODEX_HOME" in names) is (cli == "codex")
