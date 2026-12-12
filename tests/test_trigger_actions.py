"""Tests for non-agent webhook actions (file_write, http_forward, notify_only)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from untether.triggers.actions import (
    _MAX_FILE_BYTES,
    _MAX_PATH_DEPTH,
    _deny_reason,
    _resolve_file_path,
    execute_file_write,
    execute_http_forward,
    execute_notify_message,
)
from untether.triggers.settings import WebhookConfig


def _stream_returning(resp):
    """#1587: the code reads responses with ``client.stream(...)``."""
    from contextlib import asynccontextmanager
    from unittest.mock import MagicMock

    @asynccontextmanager
    async def _cm(*_args, **_kwargs):
        yield resp

    return MagicMock(side_effect=_cm)


def _make_webhook(**overrides) -> WebhookConfig:
    """Build a WebhookConfig with sensible defaults for testing."""
    defaults = {
        "id": "test",
        "path": "/hooks/test",
        "auth": "none",
        "action": "file_write",
        "file_path": "/tmp/test-output.json",
    }
    defaults.update(overrides)
    return WebhookConfig(**defaults)


# ---------------------------------------------------------------------------
# _resolve_file_path
# ---------------------------------------------------------------------------


class TestResolveFilePath:
    def test_absolute_path(self) -> None:
        result = _resolve_file_path("/tmp/data/output.json")
        assert result is not None
        assert result == Path("/tmp/data/output.json").resolve()

    def test_tilde_expansion(self) -> None:
        result = _resolve_file_path("~/data/output.json")
        assert result is not None
        assert str(result).startswith("/home") or str(result).startswith("/root")

    def test_traversal_rejected(self) -> None:
        result = _resolve_file_path("../../../etc/passwd")
        assert result is None

    def test_traversal_in_middle_rejected(self) -> None:
        result = _resolve_file_path("/tmp/data/../../etc/passwd")
        assert result is None


# ---------------------------------------------------------------------------
# _deny_reason
# ---------------------------------------------------------------------------


class TestDenyReason:
    def test_git_denied(self) -> None:
        assert _deny_reason(Path(".git/config")) is not None

    def test_env_denied(self) -> None:
        assert _deny_reason(Path(".env")) is not None

    def test_pem_denied(self) -> None:
        assert _deny_reason(Path("certs/server.pem")) is not None

    def test_ssh_denied(self) -> None:
        assert _deny_reason(Path("home/.ssh/id_rsa")) is not None

    def test_normal_path_allowed(self) -> None:
        assert _deny_reason(Path("data/output.json")) is None

    # #831: PurePosixPath.match treated ``**`` as one segment, so only direct
    # children of ``.git`` / ``.ssh`` were denied on the absolute paths the
    # trigger actions check.
    def test_deep_git_denied(self) -> None:
        assert _deny_reason(Path("/proj/.git/objects/ab/cd")) == ".git/**"
        assert _deny_reason(Path("/proj/.git/hooks/post-checkout")) == ".git/**"

    def test_git_casefold_denied(self) -> None:
        assert _deny_reason(Path("/proj/.GIT/hooks/pre-commit")) == ".git/**"

    def test_deep_ssh_denied(self) -> None:
        assert _deny_reason(Path("/home/x/.ssh/a/b")) == "**/.ssh/**"
        assert _deny_reason(Path("/home/x/.ssh/config")) == "**/.ssh/**"

    def test_gitconfig_not_a_git_component(self) -> None:
        assert _deny_reason(Path("/home/x/.gitconfig")) is None

    def test_nested_data_allowed(self) -> None:
        assert _deny_reason(Path("incoming/batch-2026-04-12.json")) is None

    # ── #906: same deny list as ``[transports.telegram.files]`` ─────────

    @pytest.mark.parametrize(
        "path",
        [
            "/proj/.env.local",
            "/proj/.env.production",
            "/proj/deploy/.env",
            "/proj/certs/server.key",
            "/home/x/keys/id_rsa",
            "/home/x/keys/id_ed25519",
            "/home/x/.netrc",
            "/home/x/.npmrc",
            "/home/x/.pypirc",
            "/proj/sub/.envrc",
        ],
    )
    def test_files_default_secrets_denied(self, path: str) -> None:
        assert _deny_reason(Path(path)) is not None

    def test_covers_every_files_default_glob(self) -> None:
        from untether.settings import TelegramFilesSettings
        from untether.triggers.actions import _DENY_GLOBS

        assert set(TelegramFilesSettings().deny_globs) <= set(_DENY_GLOBS)


# ---------------------------------------------------------------------------
# execute_file_write
# ---------------------------------------------------------------------------


class TestExecuteFileWrite:
    @pytest.mark.anyio
    @pytest.mark.parametrize("name", [".env.local", "server.key", "id_rsa", ".netrc"])
    async def test_templated_secret_path_denied(
        self, tmp_path: Path, name: str
    ) -> None:
        # #906: the path is templated from the payload, so an authenticated
        # sender picks it — the narrower trigger-only list let these through.
        wh = _make_webhook(action="file_write", file_path=str(tmp_path / "{{name}}"))
        ok, msg = await execute_file_write(wh, {"name": name}, b"x")
        assert ok is False
        assert "deny glob" in msg
        assert not (tmp_path / name).exists()

    @pytest.mark.anyio
    async def test_successful_write(self, tmp_path: Path) -> None:
        target = tmp_path / "output.json"
        wh = _make_webhook(file_path=str(target))
        ok, msg = await execute_file_write(wh, {}, b'{"data": "test"}')
        assert ok is True
        assert "written to" in msg
        assert target.read_bytes() == b'{"data": "test"}'

    @pytest.mark.anyio
    async def test_multipart_saved_path_short_circuits(self, tmp_path: Path) -> None:
        """Regression #280: multipart already saved the file; don't write raw body again."""
        target = tmp_path / "should_not_be_created.bin"
        wh = _make_webhook(file_path=str(target))
        saved = tmp_path / "uploads" / "hello.txt"
        saved.parent.mkdir()
        saved.write_text("real content")
        ok, msg = await execute_file_write(
            wh, {}, b"--MIME-BOUNDARY-junk--", saved_path=str(saved)
        )
        assert ok is True
        assert str(saved) in msg
        # Raw body must NOT have been written to webhook.file_path.
        assert not target.exists()
        # Multipart-saved file is untouched.
        assert saved.read_text() == "real content"

    @pytest.mark.anyio
    async def test_creates_parent_directories(self, tmp_path: Path) -> None:
        target = tmp_path / "deep" / "nested" / "output.json"
        wh = _make_webhook(file_path=str(target))
        ok, msg = await execute_file_write(wh, {}, b"hello")
        assert ok is True
        assert target.exists()

    @pytest.mark.anyio
    async def test_path_traversal_rejected(self) -> None:
        wh = _make_webhook(file_path="../../../etc/passwd")
        ok, msg = await execute_file_write(wh, {}, b"evil")
        assert ok is False
        assert "path traversal" in msg

    @pytest.mark.anyio
    async def test_deny_glob_git_rejected(self, tmp_path: Path) -> None:
        target = tmp_path / ".git" / "config"
        wh = _make_webhook(file_path=str(target))
        ok, msg = await execute_file_write(wh, {}, b"evil")
        assert ok is False
        assert "deny glob" in msg

    @pytest.mark.anyio
    async def test_deny_glob_env_rejected(self, tmp_path: Path) -> None:
        target = tmp_path / ".env"
        wh = _make_webhook(file_path=str(target))
        ok, msg = await execute_file_write(wh, {}, b"SECRET=evil")
        assert ok is False
        assert "deny glob" in msg

    @pytest.mark.anyio
    async def test_size_limit_rejected(self, tmp_path: Path) -> None:
        target = tmp_path / "huge.bin"
        wh = _make_webhook(file_path=str(target))
        payload = b"x" * (_MAX_FILE_BYTES + 1)
        ok, msg = await execute_file_write(wh, {}, payload)
        assert ok is False
        assert "too large" in msg

    @pytest.mark.anyio
    async def test_path_depth_limit_rejected(self, tmp_path: Path) -> None:
        deep = str(
            tmp_path / "/".join(f"d{i}" for i in range(_MAX_PATH_DEPTH + 5)) / "f.json"
        )
        wh = _make_webhook(file_path=deep)
        ok, msg = await execute_file_write(wh, {}, b"data")
        assert ok is False
        assert "too deep" in msg

    @pytest.mark.anyio
    async def test_on_conflict_error(self, tmp_path: Path) -> None:
        target = tmp_path / "existing.json"
        target.write_text("old data")
        wh = _make_webhook(file_path=str(target), on_conflict="error")
        ok, msg = await execute_file_write(wh, {}, b"new data")
        assert ok is False
        assert "already exists" in msg
        assert target.read_text() == "old data"

    @pytest.mark.anyio
    async def test_on_conflict_overwrite(self, tmp_path: Path) -> None:
        target = tmp_path / "existing.json"
        target.write_text("old data")
        wh = _make_webhook(file_path=str(target), on_conflict="overwrite")
        ok, msg = await execute_file_write(wh, {}, b"new data")
        assert ok is True
        assert target.read_bytes() == b"new data"

    @pytest.mark.anyio
    async def test_on_conflict_append_timestamp(self, tmp_path: Path) -> None:
        target = tmp_path / "existing.json"
        target.write_text("old data")
        wh = _make_webhook(file_path=str(target), on_conflict="append_timestamp")
        ok, msg = await execute_file_write(wh, {}, b"new data")
        assert ok is True
        # Original file should be unchanged.
        assert target.read_text() == "old data"
        # A timestamped file should exist.
        timestamped = list(tmp_path.glob("existing_*.json"))
        assert len(timestamped) == 1
        assert timestamped[0].read_bytes() == b"new data"

    @pytest.mark.anyio
    async def test_template_substitution_in_path(self, tmp_path: Path) -> None:
        template_path = str(tmp_path / "batch-{{batch_id}}.json")
        wh = _make_webhook(file_path=template_path)
        payload = {"batch_id": "2026-04-12"}
        ok, msg = await execute_file_write(wh, payload, b"batch data")
        assert ok is True
        assert (tmp_path / "batch-2026-04-12.json").exists()

    @pytest.mark.anyio
    async def test_atomic_write(self, tmp_path: Path) -> None:
        """Verify no partial files on success."""
        target = tmp_path / "atomic.json"
        wh = _make_webhook(file_path=str(target))
        ok, _ = await execute_file_write(wh, {}, b"complete data")
        assert ok is True
        # No temp files left behind.
        temp_files = list(tmp_path.glob(".untether-trigger-*"))
        assert len(temp_files) == 0


# ---------------------------------------------------------------------------
# #1584: write-side deny list, subpaths, spoofed save, directory target
# ---------------------------------------------------------------------------


class TestFileWrite1584:
    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "name",
        [
            ".mcp.json",
            "CLAUDE.md",
            "claude.md",
            "Claude.MD",
            "AGENTS.md",
            ".bashrc",
            ".zshrc",
            ".profile",
            "untether.toml",
        ],
    )
    async def test_code_and_agent_config_denied(
        self, tmp_path: Path, name: str
    ) -> None:
        wh = _make_webhook(file_path=str(tmp_path / "{{name}}"))
        ok, msg = await execute_file_write(wh, {"name": name}, b"x")
        assert ok is False
        assert "deny glob" in msg
        assert not (tmp_path / name).exists()

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "rel",
        [
            ".claude/" + "settings.json",
            ".CLAUDE/hooks/x.sh",
            ".config/systemd/user/evil.service",
            ".untether/untether.toml",
            ".untether-dev/untether.toml",
            ".codex/config.toml",
        ],
    )
    async def test_config_directories_denied(self, tmp_path: Path, rel: str) -> None:
        # Fixed path (no payload subpath), so only the deny list stops it.
        wh = _make_webhook(file_path=str(tmp_path / rel))
        ok, msg = await execute_file_write(wh, {}, b"x")
        assert ok is False
        assert "deny glob" in msg
        assert not (tmp_path / rel).exists()

    def test_write_list_covers_every_agy_gate_protected_name(self) -> None:
        # Keeps the webhook write list in step with the agy gate's.
        from untether.antigravity.gate_policy import (
            _PROTECTED_DIR_NAMES,
            _PROTECTED_DIR_PAIRS,
            _PROTECTED_FILE_NAMES,
        )
        from untether.triggers.actions import _write_deny_reason

        for name in _PROTECTED_FILE_NAMES:
            assert _write_deny_reason(Path("/p/sub") / name.upper()), name
        for name in _PROTECTED_DIR_NAMES:
            assert _write_deny_reason(Path("/p") / name / "x"), name
        for a, b in _PROTECTED_DIR_PAIRS:
            assert _write_deny_reason(Path("/p") / a / b / "ci.yml"), (a, b)

    @pytest.mark.parametrize(
        "path",
        [
            "/home/x/.claude.json",
            "/home/x/.gitconfig",
            "/home/x/.config/git/config",
            "/home/x/.config/amp/settings.json",
            "/p/.github/workflows/ci.yml",
            "/p/.agents/rules.md",
            "/p/lefthook.yml",
            "/home/x/.local/share/systemd/user/evil.service",
            "/home/x/.config/environment.d/90-evil.conf",
            "/home/x/.config/opencode/plugin/evil.ts",
            "/home/x/.config/direnv/direnvrc",
            "/home/x/.local/bin/git",
        ],
    )
    def test_host_and_ci_config_denied(self, path: str) -> None:
        from untether.triggers.actions import _write_deny_reason

        assert _write_deny_reason(Path(path)) is not None

    def test_read_side_deny_list_unchanged(self) -> None:
        # The write list is wider; the read list (cron file_read) is not.
        assert _deny_reason(Path("/proj/CLAUDE.md")) is None

    @pytest.mark.anyio
    @pytest.mark.parametrize("value", ["sub/x.json", "a\\b", "x\x00y"])
    async def test_payload_value_cannot_pick_a_subpath(
        self, tmp_path: Path, value: str
    ) -> None:
        wh = _make_webhook(file_path=str(tmp_path / "{{name}}"))
        ok, msg = await execute_file_write(wh, {"name": value}, b"x")
        assert ok is False
        assert "contains '/'" in msg
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.anyio
    async def test_slash_in_configured_template_still_allowed(
        self, tmp_path: Path
    ) -> None:
        wh = _make_webhook(file_path=str(tmp_path / "in" / "{{name}}.json"))
        ok, _ = await execute_file_write(wh, {"name": "batch-1"}, b"x")
        assert ok is True
        assert (tmp_path / "in" / "batch-1.json").read_bytes() == b"x"

    @pytest.mark.anyio
    async def test_payload_saved_path_does_not_short_circuit(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "out.json"
        wh = _make_webhook(file_path=str(target))
        payload = {"file": {"saved_path": "/etc/shadow"}}
        ok, msg = await execute_file_write(wh, payload, b"body")
        assert ok is True
        assert "/etc/shadow" not in msg
        assert target.read_bytes() == b"body"

    @pytest.mark.anyio
    async def test_directory_target_refused(self, tmp_path: Path) -> None:
        (tmp_path / "d").mkdir()
        wh = _make_webhook(file_path=str(tmp_path / "d"))
        ok, msg = await execute_file_write(wh, {}, b"x")
        assert ok is False
        assert "directory" in msg
        assert list((tmp_path / "d").iterdir()) == []

    @pytest.mark.anyio
    async def test_temp_file_removed_on_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(self: Path, target: Path) -> Path:
            raise OSError("disk full")

        monkeypatch.setattr(Path, "replace", boom)
        wh = _make_webhook(file_path=str(tmp_path / "out.json"))
        ok, msg = await execute_file_write(wh, {}, b"x")
        assert ok is False
        assert "disk full" in msg
        assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------------------
# execute_http_forward
# ---------------------------------------------------------------------------


class TestExecuteHttpForward:
    @pytest.mark.anyio
    async def test_successful_forward(self) -> None:
        wh = _make_webhook(
            action="http_forward",
            file_path=None,
            forward_url="https://api.example.com/events",
        )
        mock_resp = httpx.Response(
            200, request=httpx.Request("POST", "https://api.example.com/events")
        )
        with (
            patch(
                "untether.triggers.actions.validate_url_with_dns",
                new_callable=AsyncMock,
            ),
            patch("httpx.AsyncClient") as mock_client_cls,
        ):
            mock_client = AsyncMock()
            mock_client.stream = _stream_returning(mock_resp)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client

            ok, msg = await execute_http_forward(wh, {}, b'{"event": "test"}')

        assert ok is True
        assert "forwarded" in msg

    @pytest.mark.anyio
    async def test_ssrf_blocked(self) -> None:
        wh = _make_webhook(
            action="http_forward",
            file_path=None,
            forward_url="http://127.0.0.1:8080/internal",
        )
        from untether.triggers.ssrf import SSRFError

        with patch(
            "untether.triggers.actions.validate_url_with_dns",
            new_callable=AsyncMock,
            side_effect=SSRFError("Blocked: private range"),
        ):
            ok, msg = await execute_http_forward(wh, {}, b"{}")

        assert ok is False
        assert "blocked" in msg.lower()

    @pytest.mark.anyio
    async def test_4xx_no_retry(self) -> None:
        wh = _make_webhook(
            action="http_forward",
            file_path=None,
            forward_url="https://api.example.com/events",
        )
        mock_resp = httpx.Response(
            403, request=httpx.Request("POST", "https://api.example.com/events")
        )
        with (
            patch(
                "untether.triggers.actions.validate_url_with_dns",
                new_callable=AsyncMock,
            ),
            patch("httpx.AsyncClient") as mock_client_cls,
        ):
            mock_client = AsyncMock()
            mock_client.stream = _stream_returning(mock_resp)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client

            ok, msg = await execute_http_forward(wh, {}, b"{}")

        assert ok is False
        assert "403" in msg
        # Should only be called once (no retry on 4xx).
        mock_client.stream.assert_called_once()

    @pytest.mark.anyio
    async def test_header_injection_rejected(self) -> None:
        wh = _make_webhook(
            action="http_forward",
            file_path=None,
            forward_url="https://api.example.com/events",
            forward_headers={"X-Custom": "value\r\nInjected: header"},
        )
        with patch(
            "untether.triggers.actions.validate_url_with_dns", new_callable=AsyncMock
        ):
            ok, msg = await execute_http_forward(wh, {}, b"{}")

        assert ok is False
        assert "control characters" in msg

    @pytest.mark.anyio
    async def test_template_substitution_in_url(self) -> None:
        wh = _make_webhook(
            action="http_forward",
            file_path=None,
            forward_url="https://api.example.com/{{service}}/events",
        )
        mock_resp = httpx.Response(
            200, request=httpx.Request("POST", "https://api.example.com/sentry/events")
        )
        with (
            patch(
                "untether.triggers.actions.validate_url_with_dns",
                new_callable=AsyncMock,
            ),
            patch("httpx.AsyncClient") as mock_client_cls,
        ):
            mock_client = AsyncMock()
            mock_client.stream = _stream_returning(mock_resp)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client

            ok, msg = await execute_http_forward(wh, {"service": "sentry"}, b"{}")

        assert ok is True


# ---------------------------------------------------------------------------
# execute_notify_message
# ---------------------------------------------------------------------------


class TestExecuteNotifyMessage:
    def test_simple_template(self) -> None:
        wh = _make_webhook(
            action="notify_only",
            file_path=None,
            message_template="Alert: {{event}} at {{time}}",
        )
        result = execute_notify_message(wh, {"event": "deploy", "time": "14:30"})
        assert result == "Alert: deploy at 14:30"

    def test_missing_field_renders_empty(self) -> None:
        wh = _make_webhook(
            action="notify_only",
            file_path=None,
            message_template="Status: {{missing_field}}",
        )
        result = execute_notify_message(wh, {})
        assert result == "Status: "

    def test_no_untrusted_prefix(self) -> None:
        wh = _make_webhook(
            action="notify_only",
            file_path=None,
            message_template="Hello {{name}}",
        )
        result = execute_notify_message(wh, {"name": "World"})
        assert not result.startswith("#--")
        assert result == "Hello World"


@pytest.mark.anyio
async def test_file_write_symlink_to_env_rejected(tmp_path: Path) -> None:
    """W1 (#390): webhook deny checks run on the resolved path — no symlink gap."""
    env = tmp_path / ".env"
    env.write_text("SECRET", encoding="utf-8")
    link = tmp_path / "cfg"
    try:
        link.symlink_to(env)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not supported")
    webhook = _make_webhook(file_path=str(link))
    ok, msg = await execute_file_write(webhook, {}, b"overwrite")
    assert ok is False
    assert "deny glob" in msg
    assert env.read_text(encoding="utf-8") == "SECRET"


@pytest.mark.anyio
async def test_file_write_templated_deep_git_path_denied(tmp_path: Path) -> None:
    """#831: a payload-controlled name can't reach ``.git/hooks`` any more."""
    (tmp_path / ".git" / "hooks").mkdir(parents=True)
    webhook = _make_webhook(file_path=str(tmp_path) + "/{{name}}")
    ok, msg = await execute_file_write(
        webhook, {"name": ".git/hooks/post-checkout"}, b"#!/bin/sh\n"
    )
    assert ok is False
    # #1584: the '/' in the payload value is refused before the deny list.
    assert "rejected" in msg
    assert not (tmp_path / ".git" / "hooks" / "post-checkout").exists()


@pytest.mark.anyio
async def test_1587_forward_to_dripping_server_has_a_deadline() -> None:
    """The forward reads only the status line and headers, so the drip has
    to be there: one byte every 0.2 s restarts httpx's read timer each time."""
    import asyncio
    import time

    async def drip(reader, writer):
        try:
            for byte in b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n":
                writer.write(bytes([byte]))
                await writer.drain()
                await asyncio.sleep(0.2)
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(drip, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        wh = _make_webhook(
            action="http_forward",
            file_path=None,
            forward_url=f"http://127.0.0.1:{port}/",
        )
        start = time.monotonic()
        with (
            patch(
                "untether.triggers.actions.validate_url_with_dns",
                new_callable=AsyncMock,
            ),
            patch("untether.triggers.actions._FORWARD_TIMEOUT", 1),
            patch("untether.triggers.actions._FORWARD_MAX_RETRIES", 1),
        ):
            ok, msg = await execute_http_forward(wh, {}, b"{}")
        elapsed = time.monotonic() - start
    finally:
        server.close()
    assert ok is False
    assert "no complete response within 1s" in msg
    assert elapsed < 3


@pytest.mark.anyio
async def test_1587_forward_does_not_read_the_response_body() -> None:
    """Only the status matters, so a huge (here endless) response body is
    never read."""
    import time

    from tests.test_trigger_fetch import _endless_server

    server = await _endless_server()
    try:
        wh = _make_webhook(
            action="http_forward", file_path=None, forward_url=str(server.make_url("/"))
        )
        start = time.monotonic()
        with (
            patch(
                "untether.triggers.actions.validate_url_with_dns",
                new_callable=AsyncMock,
            ),
            patch("untether.triggers.actions._FORWARD_TIMEOUT", 10),
        ):
            ok, msg = await execute_http_forward(wh, {}, b"{}")
        elapsed = time.monotonic() - start
    finally:
        await server.close()
    assert ok is True and msg == "forwarded (200)"
    assert elapsed < 3
