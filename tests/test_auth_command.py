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


def _auth_ctx(chat_type: str, chat_id: int, args: tuple[str, ...] = ("codex",)):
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
        text="/auth " + " ".join(args),
        args_text=" ".join(args),
        args=args,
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
@pytest.mark.parametrize("args", [("codex",), ("codex", "confirm")])
async def test_auth_codex_refused_outside_private_chat(chat_type: str, args) -> None:
    """#1582: the device code must never be posted into a group (#1655: nor
    with `confirm`)."""
    ctx = _auth_ctx(chat_type, -100123, args)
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
async def test_auth_codex_login_gets_filtered_env(monkeypatch, tmp_path) -> None:
    """#1582: the login process gets the Codex allowlisted env, not ours."""
    import asyncio

    import untether.telegram.commands.auth as auth_mod

    monkeypatch.setenv("FAKE_SERVICE_SECRET_1582", "fake-not-a-secret")
    monkeypatch.setenv("UNTETHER__TRANSPORTS__TELEGRAM__BOT_TOKEN", "fake")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(auth_mod, "_codex_logged_in", _async_value(False))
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
    assert AuthCommand.admin_gate("codex confirm") is not None  # #1655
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


# ── #1655: device auth deletes auth.json, so ask first and keep a copy ────

_OLD_AUTH = b'{"tokens": "fake-old-login-1655"}'


def _async_value(value):
    async def _fn(*_args, **_kwargs):
        return value

    return _fn


class _LoginProc:
    """Fake `codex login --device-auth`: deletes auth.json at start, like
    0.174.0, then optionally writes a new one before exiting."""

    def __init__(self, auth, rc: int, new_auth: bytes | None, mode: str) -> None:
        import asyncio

        self.stdout = asyncio.StreamReader()
        if mode == "fail":
            self.stdout.readline = self._boom  # type: ignore[method-assign]
        elif mode == "ok":
            self.stdout.feed_data(b"https://example.test/device\nABCD-12345\n")
            self.stdout.feed_eof()
        self._auth, self._rc, self._new = auth, rc, new_auth
        self.killed = False
        auth.unlink(missing_ok=True)

    async def _boom(self):
        raise RuntimeError("telegram send failed")

    async def wait(self) -> int:
        if self._new is not None:
            self._auth.write_bytes(self._new)
        return self._rc

    def kill(self) -> None:
        self.killed = True


async def _run_auth(
    monkeypatch, tmp_path, *, args, logged_in, rc=1, new=None, mode="ok"
):
    import untether.telegram.commands.auth as auth_mod

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(auth_mod, "_codex_logged_in", _async_value(logged_in))
    monkeypatch.setattr(auth_mod.shutil, "which", lambda _c: "/usr/bin/codex")
    auth = tmp_path / "auth.json"
    backup = tmp_path / "auth.json.untether-backup"
    seen: dict = {}

    async def fake_spawn(*argv, **_kwargs):
        seen["argv"] = argv
        if backup.exists():
            seen["backup"] = backup.read_bytes()
            seen["mode"] = backup.stat().st_mode & 0o777
        seen["proc"] = _LoginProc(auth, rc, new, mode)
        return seen["proc"]

    monkeypatch.setattr(auth_mod.asyncio, "create_subprocess_exec", fake_spawn)
    ctx = _auth_ctx("private", 7, args)
    if mode == "fail":
        with pytest.raises(RuntimeError):
            await AuthCommand().handle(ctx)
        return None, seen, auth, backup
    return await AuthCommand().handle(ctx), seen, auth, backup


@pytest.mark.anyio
async def test_1655_existing_login_needs_confirmation(monkeypatch, tmp_path) -> None:
    (tmp_path / "auth.json").write_bytes(_OLD_AUTH)
    result, seen, auth, backup = await _run_auth(
        monkeypatch, tmp_path, args=("codex",), logged_in=True
    )
    assert "/auth codex confirm" in result.text
    assert seen == {}  # nothing spawned
    assert auth.read_bytes() == _OLD_AUTH
    assert not backup.exists()


@pytest.mark.anyio
async def test_1655_confirmed_backs_up_then_restores_on_failure(
    monkeypatch, tmp_path
) -> None:
    (tmp_path / "auth.json").write_bytes(_OLD_AUTH)
    result, seen, auth, backup = await _run_auth(
        monkeypatch, tmp_path, args=("codex", "confirm"), logged_in=True, rc=1
    )
    assert seen["argv"][:3] == ("codex", "login", "--device-auth")
    assert seen["backup"] == _OLD_AUTH
    assert seen["mode"] == 0o600
    assert "failed" in result.text
    assert auth.read_bytes() == _OLD_AUTH  # byte-for-byte
    assert not backup.exists()


@pytest.mark.anyio
async def test_1655_cancelled_flow_restores_and_kills(monkeypatch, tmp_path) -> None:
    (tmp_path / "auth.json").write_bytes(_OLD_AUTH)
    _, seen, auth, backup = await _run_auth(
        monkeypatch, tmp_path, args=("codex", "CONFIRM"), logged_in=True, mode="fail"
    )
    assert seen["proc"].killed
    assert auth.read_bytes() == _OLD_AUTH
    assert not backup.exists()


@pytest.mark.anyio
async def test_1655_timeout_restores(monkeypatch, tmp_path) -> None:
    import untether.telegram.commands.auth as auth_mod

    monkeypatch.setattr(auth_mod, "_AUTH_TIMEOUT_SECONDS", 0)
    (tmp_path / "auth.json").write_bytes(_OLD_AUTH)
    result, seen, auth, backup = await _run_auth(
        monkeypatch, tmp_path, args=("codex", "confirm"), logged_in=True, mode="hang"
    )
    assert "timed out" in result.text
    assert seen["proc"].killed
    assert auth.read_bytes() == _OLD_AUTH
    assert not backup.exists()


@pytest.mark.anyio
async def test_1655_success_keeps_new_login(monkeypatch, tmp_path) -> None:
    (tmp_path / "auth.json").write_bytes(_OLD_AUTH)
    new = b'{"tokens": "fake-new-login-1655"}'
    result, _, auth, backup = await _run_auth(
        monkeypatch, tmp_path, args=("codex", "confirm"), logged_in=True, rc=0, new=new
    )
    assert "completed" in result.text
    assert auth.read_bytes() == new
    assert not backup.exists()


@pytest.mark.anyio
async def test_1655_no_login_starts_straight_away(monkeypatch, tmp_path) -> None:
    result, seen, auth, backup = await _run_auth(
        monkeypatch, tmp_path, args=("codex",), logged_in=False, rc=0
    )
    assert seen["argv"][:3] == ("codex", "login", "--device-auth")
    assert "backup" not in seen
    assert "completed" in result.text
    assert not backup.exists()


@pytest.mark.anyio
@pytest.mark.parametrize("auth_present", [False, True])
async def test_1655_stale_backup_recovered(monkeypatch, tmp_path, auth_present) -> None:
    """A flow the bot never finished (restart) left its backup behind."""
    backup = tmp_path / "auth.json.untether-backup"
    backup.write_bytes(_OLD_AUTH)
    if auth_present:
        (tmp_path / "auth.json").write_bytes(b"fake-newer")
    result, seen, auth, _ = await _run_auth(
        monkeypatch, tmp_path, args=("codex",), logged_in=True
    )
    assert seen == {}
    assert auth.read_bytes() == (b"fake-newer" if auth_present else _OLD_AUTH)
    assert not backup.exists()


@pytest.mark.anyio
@pytest.mark.parametrize(("rc", "expected"), [(0, True), (1, False)])
async def test_1655_login_status_exit_code(monkeypatch, rc, expected) -> None:
    import untether.telegram.commands.auth as auth_mod

    class _Proc:
        async def wait(self) -> int:
            return rc

    monkeypatch.setattr(
        auth_mod.asyncio, "create_subprocess_exec", _async_value(_Proc())
    )
    assert await auth_mod._codex_logged_in({}) is expected


@pytest.mark.anyio
async def test_device_code_message_uses_html_parse_mode(monkeypatch, tmp_path) -> None:
    from untether.telegram.commands import auth as auth_mod
    from untether.transport import RenderedMessage

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(auth_mod, "_codex_logged_in", _async_value(False))
    monkeypatch.setattr(auth_mod.shutil, "which", lambda _cli: "/usr/bin/codex")

    async def fake_spawn(*_args, **_kwargs):
        import asyncio

        proc = _LoginProc(tmp_path / "auth.json", 1, None, "ok")
        proc.stdout = asyncio.StreamReader()
        proc.stdout.feed_data(b"https://example.test/device?a=1&b=2\nABCD-12345\n")
        proc.stdout.feed_eof()
        return proc

    monkeypatch.setattr(auth_mod.asyncio, "create_subprocess_exec", fake_spawn)
    ctx = _auth_ctx("private", 7)
    await AuthCommand().handle(ctx)
    messages = [m for m in ctx.executor.sent if isinstance(m, RenderedMessage)]
    assert len(messages) == 1
    assert messages[0].extra["parse_mode"] == "HTML"
    assert "<code>ABCD-12345</code>" in messages[0].text
    assert "https://example.test/device?a=1&amp;b=2" in messages[0].text
