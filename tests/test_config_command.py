"""Tests for /config inline settings menu command."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from untether.telegram.commands.config import (
    BACKEND,
    ConfigCommand,
    _check,
    _is_callback,
)
from untether.telegram.commands.verbose import _VERBOSE_OVERRIDES


@pytest.fixture(autouse=True)
def _clear_verbose():
    _VERBOSE_OVERRIDES.clear()
    yield
    _VERBOSE_OVERRIDES.clear()


def _make_ctx(
    args_text: str = "",
    text: str = "/config",
    chat_id: int = 123,
    config_path: Path | None = None,
    engine_ids: tuple[str, ...] = ("codex", "claude"),
    default_engine: str = "codex",
    missing: tuple[str, ...] = (),
    callback_query_id: str | None = None,
) -> MagicMock:
    """Build a minimal CommandContext-like object for testing.

    ``missing`` engines are known but not installed (#1165).
    ``callback_query_id`` marks a button tap (#1281); ``None`` = typed."""
    ctx = MagicMock()
    ctx.callback_query_id = callback_query_id
    ctx.args_text = args_text
    ctx.text = text
    ctx.message.channel_id = chat_id
    ctx.config_path = config_path
    ctx.runtime.engine_ids = engine_ids
    ctx.runtime.available_engine_ids.return_value = tuple(
        e for e in engine_ids if e not in missing
    )
    ctx.runtime.engine_availability_notes.return_value = (
        (f"not installed: {', '.join(missing)}",) if missing else ()
    )
    ctx.runtime.default_engine = default_engine
    ctx.runtime.default_context_for_chat.return_value = None
    ctx.runtime.project_default_engine.return_value = None
    ctx.executor = AsyncMock()
    ctx.executor.send = AsyncMock(return_value=None)
    ctx.executor.edit = AsyncMock(return_value=None)
    # #294: most config tests don't exercise the trigger manager. Default
    # to None so the home page skips the triggers indicator and the new
    # `_page_triggers` shows the unavailable branch when invoked.
    ctx.trigger_manager = None
    # #271: triggers page reads `ctx.default_chat_id`; default to None so
    # crons_for_chat / webhooks_for_chat fall back consistently.
    ctx.default_chat_id = None
    ctx.default_engine_override = ctx.ambient_context = None
    return ctx


def _last_edit_msg(ctx: MagicMock):
    """Extract the last RenderedMessage from edit calls."""
    return ctx.executor.edit.call_args[0][1]


def _last_send_msg(ctx: MagicMock):
    """Extract the last RenderedMessage from send calls."""
    return ctx.executor.send.call_args[0][0]


def _buttons_data(msg) -> list[str]:
    """Extract all callback_data values from a rendered message."""
    buttons = msg.extra["reply_markup"]["inline_keyboard"]
    return [b["callback_data"] for row in buttons for b in row]


def _buttons_labels(msg) -> list[str]:
    """Extract all button text labels from a rendered message."""
    buttons = msg.extra["reply_markup"]["inline_keyboard"]
    return [b["text"] for row in buttons for b in row]


# ---------------------------------------------------------------------------
# Backend metadata
# ---------------------------------------------------------------------------


def test_backend_id():
    assert BACKEND.id == "config"


def test_backend_description():
    assert BACKEND.description


def test_answer_early():
    cmd = ConfigCommand()
    assert cmd.answer_early is True


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def test_check_active():
    assert _check("Off", active=True) == "✓ Off"


def test_check_inactive():
    assert _check("Off", active=False) == "Off"


def test_is_callback_true():
    ctx = _make_ctx(text="config:pm:on")
    assert _is_callback(ctx) is True


def test_is_callback_false():
    ctx = _make_ctx(text="/config")
    assert _is_callback(ctx) is False


# ---------------------------------------------------------------------------
# Confirmation toasts
# ---------------------------------------------------------------------------


class TestToasts:
    def test_toast_planmode_on(self):
        assert ConfigCommand.early_answer_toast("pm:on") == "Permission mode: on (plan)"

    def test_toast_planmode_off(self):
        assert (
            ConfigCommand.early_answer_toast("pm:off")
            == "Permission mode: off (acceptEdits)"
        )

    def test_toast_planmode_auto(self):
        # #741 `auto` is now Claude Code's own auto mode, not plan mode.
        assert ConfigCommand.early_answer_toast("pm:auto") == "Permission mode: auto"

    def test_toast_planmode_plan_auto(self):
        assert ConfigCommand.early_answer_toast("pm:pa") == "Permission mode: plan-auto"

    def test_toast_planmode_clear(self):
        assert ConfigCommand.early_answer_toast("pm:clr") == "Permission mode: cleared"

    def test_no_pm_toast_says_plan_mode(self):
        """#747: every Claude pm toast says "Permission mode:"."""
        for action in ("on", "off", "pa", "auto", "clr"):
            toast = ConfigCommand.early_answer_toast(f"pm:{action}")
            assert toast is not None
            assert toast.startswith("Permission mode:")
        assert ConfigCommand.early_answer_toast("pm:fa") == "Approval policy: full auto"
        assert ConfigCommand.early_answer_toast("pm:ya") == "Approval mode: full access"

    def test_toast_verbose_on(self):
        assert ConfigCommand.early_answer_toast("vb:on") == "Verbose: on"

    def test_toast_verbose_off(self):
        assert ConfigCommand.early_answer_toast("vb:off") == "Verbose: off"

    def test_toast_verbose_clear(self):
        assert ConfigCommand.early_answer_toast("vb:clr") == "Verbose: cleared"

    def test_toast_engine_set(self):
        assert ConfigCommand.early_answer_toast("ag:codex") == "Engine: codex"

    def test_toast_engine_clear(self):
        assert ConfigCommand.early_answer_toast("ag:clr") == "Engine: cleared"

    def test_toast_trigger_all(self):
        assert ConfigCommand.early_answer_toast("tr:all") == "Listen: all"

    def test_toast_trigger_mentions(self):
        assert ConfigCommand.early_answer_toast("tr:men") == "Listen: mentions"

    def test_toast_trigger_clear(self):
        assert ConfigCommand.early_answer_toast("tr:clr") == "Listen: cleared"

    def test_toast_navigation_home(self):
        """No toast for navigation to home page."""
        assert ConfigCommand.early_answer_toast("home") is None

    def test_toast_navigation_sub_page(self):
        """No toast for navigating into a sub-page (no action)."""
        assert ConfigCommand.early_answer_toast("pm") is None

    def test_toast_navigation_empty(self):
        """No toast for empty args."""
        assert ConfigCommand.early_answer_toast("") is None


# ---------------------------------------------------------------------------
# Home page
# ---------------------------------------------------------------------------


class TestHomePage:
    @pytest.mark.anyio
    async def test_home_sends_new_message(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path)
        await cmd.handle(ctx)
        ctx.executor.send.assert_called_once()
        ctx.executor.edit.assert_not_called()

    @pytest.mark.anyio
    async def test_home_callback_edits_message(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="home", text="config:home", config_path=state_path)
        await cmd.handle(ctx)
        ctx.executor.edit.assert_called_once()
        ctx.executor.send.assert_not_called()

    @pytest.mark.anyio
    async def test_home_shows_settings_header(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path)
        await cmd.handle(ctx)
        assert "settings" in _last_send_msg(ctx).text.lower()

    @pytest.mark.anyio
    async def test_home_shows_plan_mode_when_claude(self, tmp_path):
        """Plan mode label and button visible when engine is claude."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Permission mode" in msg.text
        assert "config:pm" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_home_hides_plan_mode_when_not_supported(self, tmp_path):
        """Plan mode label and button hidden for unsupported engines."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="opencode")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Permission mode" not in msg.text
        assert "Approval" not in msg.text
        assert "config:pm" not in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_home_shows_engine(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="codex")
        await cmd.handle(ctx)
        assert "codex" in _last_send_msg(ctx).text

    @pytest.mark.anyio
    async def test_home_has_nav_buttons_claude(self, tmp_path):
        """When engine is claude, all nav buttons present."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        await cmd.handle(ctx)
        data = _buttons_data(_last_send_msg(ctx))
        assert "config:pm" in data
        assert "config:vb" in data
        assert "config:ag" in data
        assert "config:tr" in data
        assert "config:dp" in data

    @pytest.mark.anyio
    async def test_home_has_nav_buttons_non_permission_engine(self, tmp_path):
        """When engine has no permission support, no pm button."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="opencode")
        await cmd.handle(ctx)
        data = _buttons_data(_last_send_msg(ctx))
        assert "config:pm" not in data
        assert "config:vb" in data
        assert "config:ag" in data
        assert "config:tr" in data

    @pytest.mark.anyio
    async def test_home_no_config_path(self):
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=None)
        await cmd.handle(ctx)
        ctx.executor.send.assert_called_once()
        assert "settings" in _last_send_msg(ctx).text.lower()

    @pytest.mark.anyio
    async def test_home_shows_verbose_state(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        _VERBOSE_OVERRIDES[123] = "verbose"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path)
        await cmd.handle(ctx)
        assert "on" in _last_send_msg(ctx).text.lower()


# ---------------------------------------------------------------------------
# Plan mode sub-page
# ---------------------------------------------------------------------------


class TestPlanMode:
    @pytest.mark.anyio
    async def test_planmode_page_renders(self, tmp_path):
        """Navigating to plan mode sub-page (no action) shows sub-page."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="pm",
            text="config:pm",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        ctx.executor.edit.assert_called_once()
        msg = _last_edit_msg(ctx)
        # #741 retitled: the page now also offers Claude Code's own auto mode,
        # which is not a plan mode.
        assert "Permission mode" in msg.text
        data = _buttons_data(msg)
        assert "config:pm:on" in data
        assert "config:pm:pa" in data
        assert "config:pm:auto" in data

    @pytest.mark.anyio
    async def test_planmode_set_returns_home(self, tmp_path):
        """Toggling plan mode returns to home page."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="pm:on",
            text="config:pm:on",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "settings" in msg.text.lower()  # Home page header
        assert "on" in msg.text.lower()

    @pytest.mark.anyio
    async def test_planmode_clear_returns_home(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        # Set then clear
        ctx = _make_ctx(
            args_text="pm:on",
            text="config:pm:on",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        ctx = _make_ctx(
            args_text="pm:clr",
            text="config:pm:clr",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "settings" in msg.text.lower()
        assert "default" in msg.text.lower()

    @pytest.mark.anyio
    async def test_planmode_no_config_path(self):
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="pm", text="config:pm", config_path=None)
        await cmd.handle(ctx)
        assert "Unavailable" in _last_edit_msg(ctx).text

    # --- #747 wording ---------------------------------------------------

    @staticmethod
    async def _pm_page(tmp_path) -> str:
        ctx = _make_ctx(
            args_text="pm",
            text="config:pm",
            config_path=tmp_path / "prefs.json",
            default_engine="claude",
        )
        await ConfigCommand().handle(ctx)
        return _last_edit_msg(ctx).text

    @staticmethod
    def _line(text: str, marker: str) -> str:
        matches = [ln for ln in text.splitlines() if marker in ln]
        assert len(matches) == 1, (marker, text)
        return matches[0]

    @pytest.mark.anyio
    async def test_pm_page_off_line(self, tmp_path):
        line = self._line(await self._pm_page(tmp_path), "<b>off</b>")
        assert "acceptEdits" in line
        assert "ask you here first" in line
        assert "run freely" not in line
        assert "no approval needed" not in line

    @pytest.mark.anyio
    async def test_pm_page_on_line(self, tmp_path):
        line = self._line(await self._pm_page(tmp_path), "<b>on</b>")
        assert "(plan)" in line
        assert "without editing files" in line
        assert "approve the plan" in line
        assert "every" not in line
        assert "read-only" not in line

    @pytest.mark.anyio
    async def test_pm_page_auto_line_hedged(self, tmp_path):
        line = self._line(await self._pm_page(tmp_path), "<b>auto</b>")
        assert "falls back" in line

    @pytest.mark.anyio
    async def test_pm_page_default_note(self, tmp_path):
        text = await self._pm_page(tmp_path)
        assert "engine config" in text
        assert "no approval buttons" in text
        assert "uses Claude Code's own permission mode" not in text

    @pytest.mark.anyio
    async def test_pm_page_apply_timing(self, tmp_path):
        """The behaviour behind these words is pinned by
        test_live_session_injection.py::
        test_changed_chat_options_close_session_instead_of_injecting —
        review the two together."""
        text = await self._pm_page(tmp_path)
        assert "next message" in text
        assert "background wake-ups" in text

    @pytest.mark.anyio
    async def test_pm_page_bullets_match_planmode(self, tmp_path):
        from untether.telegram.commands._permission_mode_text import (
            CLAUDE_MODE_TEXT,
        )

        text = await self._pm_page(tmp_path)
        for stored in ("acceptEdits", "plan", "plan-auto", "auto"):
            assert CLAUDE_MODE_TEXT[stored].summary in text

    @pytest.mark.anyio
    async def test_pm_page_learn_more_line_untouched(self, tmp_path):
        text = await self._pm_page(tmp_path)
        assert "📖" in text
        assert "Learn more" in text


class TestPermissionModeHomeHints:
    """#747: /config home hints for Claude permission modes."""

    @staticmethod
    async def _home_after(tmp_path, action: str | None) -> str:
        state_path = tmp_path / "prefs.json"
        if action is not None:
            ctx = _make_ctx(
                args_text=f"pm:{action}",
                text=f"config:pm:{action}",
                config_path=state_path,
                default_engine="claude",
            )
            await ConfigCommand().handle(ctx)
            return _last_edit_msg(ctx).text
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        await ConfigCommand().handle(ctx)
        return _last_send_msg(ctx).text

    @pytest.mark.anyio
    async def test_home_hint_off(self, tmp_path):
        text = await self._home_after(tmp_path, "off")
        assert "Permission mode: <b>off</b>  · edits run, others ask" in text
        assert "run freely" not in text

    @pytest.mark.anyio
    async def test_home_hint_on(self, tmp_path):
        text = await self._home_after(tmp_path, "on")
        assert "Permission mode: <b>on</b>  · approve the plan first" in text
        assert "approve actions" not in text

    @pytest.mark.anyio
    async def test_home_hint_no_override(self, tmp_path):
        text = await self._home_after(tmp_path, None)
        assert "Permission mode: <b>engine default</b>  · from engine config" in text
        assert "agent decides" not in text

    @pytest.mark.anyio
    async def test_home_hint_codex_gemini_unchanged(self, tmp_path):
        ctx = _make_ctx(config_path=tmp_path / "prefs.json", default_engine="codex")
        await ConfigCommand().handle(ctx)
        assert (
            "Approval policy: <b>full auto</b>  · Codex's own sandbox"
            in _last_send_msg(ctx).text
        )
        ctx = _make_ctx(
            config_path=tmp_path / "prefs.json",
            default_engine="gemini",
            engine_ids=("gemini",),
        )
        await ConfigCommand().handle(ctx)
        assert "read-only</b>  · write tools blocked" in _last_send_msg(ctx).text

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("stored", "ui"),
        [
            ("default", "manual"),
            ("manual", "manual"),
            ("dontAsk", "dontAsk"),
            ("bypassPermissions", "bypassPermissions"),
        ],
    )
    async def test_stored_mode_not_labelled_off(self, tmp_path, stored, ui):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "claude", EngineOverrides(permission_mode=stored)
        )
        home = await self._home_after(tmp_path, None)
        assert f"Permission mode: <b>{ui}</b>" in home
        ctx = _make_ctx(
            args_text="pm",
            text="config:pm",
            config_path=state_path,
            default_engine="claude",
        )
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert f"Current: <b>{ui}</b>" in msg.text
        pm_labels = [
            b["text"]
            for row in msg.extra["reply_markup"]["inline_keyboard"]
            for b in row
            if b["callback_data"].startswith("config:pm:")
        ]
        assert not any(label.startswith("✓") for label in pm_labels)

    @pytest.mark.anyio
    async def test_planmode_has_back_button(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="pm",
            text="config:pm",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        assert "config:home" in _buttons_data(_last_edit_msg(ctx))

    @pytest.mark.anyio
    async def test_planmode_guard_unsupported_engine(self, tmp_path):
        """Permission mode page shows guard for unsupported engines."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="pm",
            text="config:pm",
            config_path=state_path,
            default_engine="opencode",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Only available for" in msg.text
        assert "config:home" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_planmode_guard_unsupported_with_override(self, tmp_path):
        """Permission mode guard respects per-chat engine override."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_default_engine(123, "opencode")

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="pm",
            text="config:pm",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Only available for" in msg.text


# ---------------------------------------------------------------------------
# Codex approval policy (via plan mode page)
# ---------------------------------------------------------------------------


class TestLoopMode:
    """Cover the new ``/config:loop`` sub-page (#289)."""

    @pytest.mark.anyio
    async def test_loop_page_renders(self, tmp_path):
        """Navigating to loop sub-page shows the toggle UI."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="loop",
            text="config:loop",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Loop mode" in msg.text
        # Toggle row + cost-budget deeplink + back
        assert "config:loop:on" in _buttons_data(msg)
        assert "config:loop:off" in _buttons_data(msg)
        assert "config:loop:clr" in _buttons_data(msg)
        assert "config:cu" in _buttons_data(msg)
        assert "config:home" in _buttons_data(msg)
        # Cost+quota warning must be visible before user toggles ON
        assert "Cost" in msg.text
        assert "quota" in msg.text.lower()

    @pytest.mark.anyio
    async def test_loop_page_hidden_for_non_claude(self, tmp_path):
        """LOOP_SUPPORTED_ENGINES = {claude} — Codex must show the
        unavailable message instead of the toggle."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="loop",
            text="config:loop",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Only available for Claude Code" in msg.text
        # No toggle buttons in this branch
        assert "config:loop:on" not in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_loop_set_on_returns_home(self, tmp_path):
        """Toggling Loop on returns to home page."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="loop:on",
            text="config:loop:on",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "settings" in msg.text.lower()  # home page header

    @pytest.mark.anyio
    async def test_loop_clear_resets_per_chat_override(self, tmp_path):
        """Clear → loop_enabled goes back to None (follows global)."""
        from untether.telegram.chat_prefs import (
            ChatPrefsStore,
            resolve_prefs_path,
        )

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        # Set on, then clear.
        ctx = _make_ctx(
            args_text="loop:on",
            text="config:loop:on",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        ctx = _make_ctx(
            args_text="loop:clr",
            text="config:loop:clr",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        # Verify persisted state is None
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "claude")
        assert override is None or override.loop_enabled is None

    @pytest.mark.anyio
    async def test_loop_no_config_path(self):
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="loop", text="config:loop", config_path=None)
        await cmd.handle(ctx)
        assert "Unavailable" in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_loop_button_in_home_for_claude(self, tmp_path):
        """The 🔁 Loop mode button must render on the Claude home page."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "config:loop" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_loop_button_hidden_in_home_for_codex(self, tmp_path):
        """The 🔁 Loop mode button must NOT render on a Codex home page."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="codex")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "config:loop" not in _buttons_data(msg)


def _app_server(ctx: MagicMock) -> MagicMock:
    """#421: the Codex runner this ctx resolves runs the app-server transport."""
    ctx.runtime.resolve_runner.return_value.runner.transport = "app-server"
    return ctx


class TestCodexTiers421:
    """#421: five tiers on app-server, two on exec, the stale-tap rule, the
    home label and Diff preview."""

    @pytest.mark.anyio
    async def test_app_server_page_offers_five_tiers(self, tmp_path):
        ctx = _app_server(
            _make_ctx(
                args_text="pm",
                text="config:pm",
                config_path=tmp_path / "prefs.json",
                default_engine="codex",
            )
        )
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        data = _buttons_data(msg)
        for action in ("fa", "safe", "ask", "aw", "rev", "cxc"):
            assert f"config:pm:{action}" in data
        assert "Ask before writes" in msg.text
        assert "Cron and webhook runs never ask" in msg.text

    @pytest.mark.anyio
    async def test_exec_page_offers_two_tiers(self, tmp_path):
        ctx = _make_ctx(
            args_text="pm",
            text="config:pm",
            config_path=tmp_path / "prefs.json",
            default_engine="codex",
        )
        await ConfigCommand().handle(ctx)
        data = _buttons_data(_last_edit_msg(ctx))
        assert [d for d in data if d.startswith("config:pm:")] == [
            "config:pm:fa",
            "config:pm:safe",
            "config:pm:cxc",
        ]

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("action", "stored", "toast"),
        [
            ("ask", "ask", "Approval policy: ask me"),
            ("aw", "ask-writes", "Approval policy: ask before writes"),
            ("rev", "review", "Approval policy: auto-review"),
        ],
    )
    async def test_each_tier_tap_stores_its_mode(self, tmp_path, action, stored, toast):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"
        ctx = _app_server(
            _make_ctx(
                args_text=f"pm:{action}",
                text=f"config:pm:{action}",
                config_path=state_path,
                default_engine="codex",
                callback_query_id="cb-t",
            )
        )
        await ConfigCommand().handle(ctx)
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "codex")
        assert override is not None and override.permission_mode == stored
        assert ConfigCommand.pop_late_toast("cb-t") == toast

    @pytest.mark.anyio
    async def test_app_server_tier_tap_on_exec_is_stale(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.commands.config import _STALE_TOAST

        state_path = tmp_path / "prefs.json"
        ctx = _make_ctx(
            args_text="pm:ask",
            text="config:pm:ask",
            config_path=state_path,
            default_engine="codex",
            callback_query_id="cb-s",
        )
        await ConfigCommand().handle(ctx)
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        assert await prefs.get_engine_override(123, "codex") is None
        assert ConfigCommand.pop_late_toast("cb-s") == _STALE_TOAST

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("transport", "label"),
        [("app-server", "ask me"), ("exec", "ask me (needs app-server)")],
    )
    async def test_home_label_per_transport(self, tmp_path, transport, label):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "codex", EngineOverrides(permission_mode="ask")
        )
        ctx = _make_ctx(config_path=state_path, default_engine="codex")
        if transport == "app-server":
            _app_server(ctx)
        await ConfigCommand().handle(ctx)
        text = _last_send_msg(ctx).text
        assert label in text
        # Codex's own hint, never Antigravity's "asks before shell, web, MCP".
        assert "shell, web, MCP" not in text
        if transport == "app-server":
            assert "asks before network or outside files" in text

    @pytest.mark.anyio
    async def test_diff_preview_shown_on_app_server_only(self, tmp_path):
        ctx = _make_ctx(config_path=tmp_path / "prefs.json", default_engine="codex")
        await ConfigCommand().handle(ctx)
        assert "config:dp" not in _buttons_data(_last_send_msg(ctx))
        ctx = _app_server(
            _make_ctx(config_path=tmp_path / "prefs.json", default_engine="codex")
        )
        await ConfigCommand().handle(ctx)
        assert "config:dp" in _buttons_data(_last_send_msg(ctx))

    @pytest.mark.anyio
    async def test_diff_preview_page_codex_note(self, tmp_path):
        ctx = _app_server(
            _make_ctx(
                args_text="dp",
                text="config:dp",
                config_path=tmp_path / "prefs.json",
                default_engine="codex",
            )
        )
        await ConfigCommand().handle(ctx)
        text = _last_edit_msg(ctx).text
        assert "Ask before writes" in text
        assert "config:dp:on" in _buttons_data(_last_edit_msg(ctx))


class TestCodexApprovalPolicy:
    @pytest.mark.anyio
    async def test_approval_policy_page_renders(self, tmp_path):
        """Navigating to pm page with codex engine shows approval policy."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="pm",
            text="config:pm",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Approval policy" in msg.text
        assert "full auto" in msg.text.lower()
        data = _buttons_data(msg)
        assert "config:pm:fa" in data
        assert "config:pm:safe" in data

    @pytest.mark.anyio
    async def test_set_safe_mode(self, tmp_path):
        """Setting safe mode stores permission_mode='safe'."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="pm:safe",
            text="config:pm:safe",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "codex")
        assert override is not None
        assert override.permission_mode == "safe"

    @pytest.mark.anyio
    async def test_set_full_auto_clears_permission(self, tmp_path):
        """Setting full auto clears permission_mode."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        from untether.telegram.engine_overrides import EngineOverrides

        await prefs.set_engine_override(
            123, "codex", EngineOverrides(permission_mode="safe")
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="pm:fa",
            text="config:pm:fa",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        override = await prefs.get_engine_override(123, "codex")
        # "full auto" maps to "auto" which clears to None
        assert override is None or override.permission_mode is None

    @pytest.mark.anyio
    async def test_clear_button_is_the_pages_own_1155(self, tmp_path):
        """#1155: the Codex page's Clear override has its own action, so its
        toast names the page ("Approval policy"), not "Permission mode"."""
        state_path = tmp_path / "prefs.json"
        ctx = _make_ctx(
            args_text="pm",
            text="config:pm",
            config_path=state_path,
            default_engine="codex",
        )
        await ConfigCommand().handle(ctx)
        data = _buttons_data(_last_edit_msg(ctx))
        assert "config:pm:cxc" in data
        assert "config:pm:clr" not in data
        assert ConfigCommand.early_answer_toast("pm:cxc") == (
            "Approval policy: cleared"
        )
        # Claude's (shared) Clear toast is unchanged.
        assert ConfigCommand.early_answer_toast("pm:clr") == (
            "Permission mode: cleared"
        )

    @pytest.mark.anyio
    async def test_clear_action_clears_override_1155(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        for action in ("cxc", "clr"):  # typed `/config pm:clr` still works
            await prefs.set_engine_override(
                123, "codex", EngineOverrides(permission_mode="safe")
            )
            ctx = _make_ctx(
                args_text=f"pm:{action}",
                text=f"config:pm:{action}",
                config_path=state_path,
                default_engine="codex",
            )
            await ConfigCommand().handle(ctx)
            override = await prefs.get_engine_override(123, "codex")
            assert override is None or override.permission_mode is None

    @pytest.mark.anyio
    async def test_home_page_shows_codex_permission(self, tmp_path):
        """Home page shows approval policy for codex engine."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "codex", EngineOverrides(permission_mode="safe")
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="codex")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "safe" in msg.text.lower()

    @pytest.mark.anyio
    async def test_codex_page_copy_describes_sandbox(self, tmp_path):
        """#830: the page describes the real sandbox behaviour, not a placebo."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="pm",
            text="config:pm",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        text = _last_edit_msg(ctx).text
        assert "read-only" in text
        assert "sandbox" in text
        assert "/tmp" in text
        assert "untrusted" not in text

    @pytest.mark.anyio
    async def test_codex_home_hint_safe_read_only(self, tmp_path):
        from untether.telegram.chat_prefs import shared_prefs_store
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="codex")
        await cmd.handle(ctx)
        assert "Codex's own sandbox" in _last_send_msg(ctx).text

        # The command's own store: a second store can miss a write in the same mtime tick.
        prefs = shared_prefs_store(state_path)
        await prefs.set_engine_override(
            123, "codex", EngineOverrides(permission_mode="safe")
        )
        ctx = _make_ctx(config_path=state_path, default_engine="codex")
        await cmd.handle(ctx)
        text = _last_send_msg(ctx).text
        assert "read-only sandbox" in text
        assert "untrusted" not in text


# ---------------------------------------------------------------------------
# Gemini approval mode (via plan mode page)
# ---------------------------------------------------------------------------


class TestGeminiApprovalMode:
    @pytest.mark.anyio
    async def test_approval_mode_page_renders(self, tmp_path):
        """Navigating to pm page with gemini engine shows approval mode."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="pm",
            text="config:pm",
            config_path=state_path,
            default_engine="gemini",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Approval mode" in msg.text
        assert "config:pm:ya" in _buttons_data(msg)
        assert "config:pm:ro" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_set_full_access_stores_yolo(self, tmp_path):
        """Setting full access stores 'yolo' as permission_mode."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="pm:ya",
            text="config:pm:ya",
            config_path=state_path,
            default_engine="gemini",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "settings" in msg.text.lower()  # Returns to home
        assert "full access" in msg.text.lower()

        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "gemini")
        assert override is not None
        assert override.permission_mode == "yolo"

    @pytest.mark.anyio
    async def test_set_readonly_clears_permission(self, tmp_path):
        """Setting read-only clears the permission_mode override."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "gemini", EngineOverrides(permission_mode="yolo")
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="pm:ro",
            text="config:pm:ro",
            config_path=state_path,
            default_engine="gemini",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "settings" in msg.text.lower()
        assert "read-only" in msg.text.lower()

    @pytest.mark.anyio
    async def test_clear_returns_home(self, tmp_path):
        """Clearing approval mode returns to home page."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="pm:ya",
            text="config:pm:ya",
            config_path=state_path,
            default_engine="gemini",
        )
        await cmd.handle(ctx)
        ctx = _make_ctx(
            args_text="pm:clr",
            text="config:pm:clr",
            config_path=state_path,
            default_engine="gemini",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "settings" in msg.text.lower()

    @pytest.mark.anyio
    async def test_home_shows_approval_mode_for_gemini(self, tmp_path):
        """Home page shows 'Approval mode' label and button for gemini."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="gemini")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Approval mode" in msg.text
        assert "config:pm" in _buttons_data(msg)
        # Should NOT show Claude-specific features
        assert "Permission mode" not in msg.text
        assert "Ask mode" not in msg.text

    @pytest.mark.anyio
    async def test_home_shows_full_access_label(self, tmp_path):
        """Home page shows 'full access' when yolo is set."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "gemini", EngineOverrides(permission_mode="yolo")
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="gemini")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "full access" in msg.text.lower()

    @pytest.mark.anyio
    async def test_set_auto_edit_stores_mode(self, tmp_path):
        """Setting edit files stores 'auto_edit' as permission_mode."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="pm:ae",
            text="config:pm:ae",
            config_path=state_path,
            default_engine="gemini",
        )
        await cmd.handle(ctx)
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "gemini")
        assert override is not None
        assert override.permission_mode == "auto_edit"

    @pytest.mark.anyio
    async def test_home_shows_edit_files_label(self, tmp_path):
        """Home page shows 'edit files' when auto_edit is set."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "gemini", EngineOverrides(permission_mode="auto_edit")
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="gemini")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "edit files" in msg.text.lower()

    @pytest.mark.anyio
    async def test_approval_page_shows_three_options(self, tmp_path):
        """Gemini approval page shows read-only, edit files, and full access."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="pm",
            text="config:pm",
            config_path=state_path,
            default_engine="gemini",
        )
        await cmd.handle(ctx)
        data = _buttons_data(_last_edit_msg(ctx))
        assert "config:pm:ro" in data
        assert "config:pm:ae" in data
        assert "config:pm:ya" in data

    @pytest.mark.anyio
    async def test_approval_mode_has_back_button(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="pm",
            text="config:pm",
            config_path=state_path,
            default_engine="gemini",
        )
        await cmd.handle(ctx)
        assert "config:home" in _buttons_data(_last_edit_msg(ctx))


class TestGeminiApprovalModeToasts:
    def test_toast_full_access(self):
        assert ConfigCommand.early_answer_toast("pm:ya") == "Approval mode: full access"

    def test_toast_codex_full_auto(self):
        assert ConfigCommand.early_answer_toast("pm:fa") == "Approval policy: full auto"

    def test_toast_read_only(self):
        assert ConfigCommand.early_answer_toast("pm:ro") == "Approval mode: read-only"


# ---------------------------------------------------------------------------
# Antigravity permission mode (#558 phase 02, D21)
# ---------------------------------------------------------------------------


class TestAntigravityPermissionPage:
    @staticmethod
    def _ctx(tmp_path, action: str | None = None, *, toml_mode: str | None = None):
        args = "pm" if action is None else f"pm:{action}"
        ctx = _make_ctx(
            args_text=args,
            text=f"config:{args}",
            config_path=tmp_path / "prefs.json",
            default_engine="antigravity",
            engine_ids=("antigravity", "claude"),
        )
        ctx.runtime.resolve_runner.return_value.runner.default_permission_mode = (
            toml_mode
        )
        return ctx

    @staticmethod
    async def _override(tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        prefs = ChatPrefsStore(resolve_prefs_path(tmp_path / "prefs.json"))
        return await prefs.get_engine_override(123, "antigravity")

    @pytest.mark.anyio
    async def test_antigravity_permission_page_text_and_buttons(self, tmp_path):
        ctx = self._ctx(tmp_path)
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        text = msg.text
        assert "<b>📋 Permission mode</b>" in text
        # #1080: Ask me does ask mid-run.
        assert "can't stop mid-run to ask you" not in text
        assert "in Ask me what it asks you about first in Telegram" in text
        assert "Not a sandbox" in text
        assert "read-only" not in text.lower()
        assert "--dangerously-skip-permissions" in text
        assert "Cron and webhook runs only get this when the cron itself sets it" in (
            text
        )
        # #1037: Workspace has no shell tool, so no allow-rule tip; the
        # page says a switch across the two agent groups needs /new (#1060,
        # #980 R3-3).
        assert "command(git status)" not in text
        assert (
            "After switching between Workspace / Plan first and Ask me / Full"
            " access, send /new." in text.replace("</b>", "")
        )
        assert "started in Ask me or Full access keeps reaching for it" in text
        assert "(Workspace ↔ Plan first, Ask me ↔ Full access)" in text
        # #980: Ask me is real now, and says what it asks about.
        assert "coming soon" not in text
        assert "asks you in Telegram (with the command or a diff)" in text
        # #981: Plan first is live and says what Approve does.
        assert "Approve / Deny / Let's discuss" in text
        assert "coming soon: needs the gate)" not in text.split("Plan first")[1]
        assert "Current: <b>workspace</b> (default)" in text
        assert "interactive-approval/#antigravity-cli--permission-mode" in text
        labels = _buttons_labels(msg)
        assert labels == [
            "✓ Workspace",
            "Full access",
            # #980: no Telegram approvals on this (test) host.
            "🔒 Ask me — set up",
            "Plan first",
            "🔐 Telegram approvals",  # #980: the read-only gate status page
            "Clear override",
            "← Back",
        ]
        assert _buttons_data(msg) == [
            "config:pm:agw",
            "config:pm:agf",
            "config:gt",  # set-up button opens the status page
            "config:pm:agp",
            "config:gt",
            "config:pm:agc",
            "config:home",
        ]

    @pytest.mark.anyio
    async def test_antigravity_pm_actions_store_values(self, tmp_path):
        cmd = ConfigCommand()
        await cmd.handle(self._ctx(tmp_path, "agf"))
        assert (await self._override(tmp_path)).permission_mode == "full"
        await cmd.handle(self._ctx(tmp_path, "agw"))
        assert (await self._override(tmp_path)).permission_mode == "workspace"
        await cmd.handle(self._ctx(tmp_path, "clr"))
        override = await self._override(tmp_path)
        assert override is None or override.permission_mode is None
        # #1060: the agy page's own Clear override clears the same way.
        await cmd.handle(self._ctx(tmp_path, "agf"))
        await cmd.handle(self._ctx(tmp_path, "agc"))
        override = await self._override(tmp_path)
        assert override is None or override.permission_mode is None
        # #981: Plan first is stored like any other mode.
        await cmd.handle(self._ctx(tmp_path, "agp"))
        assert (await self._override(tmp_path)).permission_mode == "plan"
        await cmd.handle(self._ctx(tmp_path, "agc"))
        override = await self._override(tmp_path)
        assert override is None or override.permission_mode is None
        # #980: Ask me is stored like any other mode (a run on a host with
        # no Telegram approvals is refused with the install hint).
        await cmd.handle(self._ctx(tmp_path, "aga"))
        assert (await self._override(tmp_path)).permission_mode == "ask"

    @pytest.mark.anyio
    async def test_antigravity_ask_me_button_when_gate_installed(self, tmp_path):
        """#980: with the plugin installed, Ask me is a plain setter button."""
        from tests.antigravity_gate_support import install_plugin

        install_plugin()
        ctx = self._ctx(tmp_path)
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        labels = _buttons_labels(msg)
        data = _buttons_data(msg)
        assert labels[2] == "Ask me"
        assert data[2] == "config:pm:aga"

    @pytest.mark.anyio
    async def test_antigravity_pm_setter_keeps_loop_override(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        prefs = ChatPrefsStore(resolve_prefs_path(tmp_path / "prefs.json"))
        await prefs.set_engine_override(
            123,
            "antigravity",
            EngineOverrides(model="gemini-3.1-pro", loop_enabled=True),
        )
        await ConfigCommand().handle(self._ctx(tmp_path, "agf"))
        override = await self._override(tmp_path)
        assert override.permission_mode == "full"
        assert override.model == "gemini-3.1-pro"
        assert override.loop_enabled is True

    @pytest.mark.anyio
    async def test_antigravity_home_and_page_show_toml_full(self, tmp_path):
        ctx = self._ctx(tmp_path, toml_mode="full")
        await ConfigCommand().handle(ctx)
        page = _last_edit_msg(ctx)
        assert "Current: <b>full access</b> (from untether.toml)" in page.text
        assert "✓ Full access" in _buttons_labels(page)
        home = _make_ctx(
            config_path=tmp_path / "prefs.json",
            default_engine="antigravity",
            engine_ids=("antigravity",),
        )
        home.runtime.resolve_runner.return_value.runner.default_permission_mode = "full"
        await ConfigCommand().handle(home)
        text = _last_send_msg(home).text
        assert "<b>Agent controls</b> <i>(Antigravity CLI)</i>" in text
        assert (
            "Permission mode: <b>full access</b> (from untether.toml)"
            "  · all tools approved" in text
        )
        assert "config:pm" in _buttons_data(_last_send_msg(home))
        # A chat override wins over the TOML value on both pages.
        await ConfigCommand().handle(self._ctx(tmp_path, "agw", toml_mode="full"))
        home = _make_ctx(
            config_path=tmp_path / "prefs.json",
            default_engine="antigravity",
            engine_ids=("antigravity",),
        )
        await ConfigCommand().handle(home)
        assert (
            "Permission mode: <b>workspace</b>  · edits files, no shell — not a sandbox"
            in _last_send_msg(home).text
        )

    @pytest.mark.anyio
    async def test_antigravity_home_hint_default(self, tmp_path):
        home = _make_ctx(
            config_path=tmp_path / "prefs.json",
            default_engine="antigravity",
            engine_ids=("antigravity",),
        )
        await ConfigCommand().handle(home)
        assert (
            "Permission mode: <b>workspace</b> (default)"
            "  · edits files, no shell — not a sandbox" in _last_send_msg(home).text
        )

    def test_antigravity_toast_labels_present(self):
        toast = ConfigCommand.early_answer_toast
        # #1060 / #981 / #980 (R3-3): a conversation keeps the tools it
        # started with, so a switch across Workspace / Plan first (no-shell
        # agent) and Ask me / Full access (agy's default agent) needs /new.
        assert toast("pm:agw") == (
            "Permission mode: workspace — send /new if you're switching from Full"
            " access or Ask me (not from Plan first)"
        )
        assert toast("pm:agp") == (
            "Permission mode: plan first — send /new if you're switching from Full"
            " access or Ask me (not from Workspace)"
        )
        assert toast("pm:agf") == (
            "Permission mode: full access — send /new if you're switching from"
            " Workspace or Plan first (not from Ask me)"
        )
        assert toast("pm:aga") == (
            "Permission mode: ask me — send /new if you're switching from"
            " Workspace or Plan first (not from Full access)"
        )
        assert toast("pm:agc") == (
            "Permission mode: cleared — send /new if this switched between"
            " Workspace / Plan first and Ask me / Full access"
        )
        # The shared Clear toast other engines use is unchanged.
        assert toast("pm:clr") == "Permission mode: cleared"

    @pytest.mark.anyio
    async def test_gemini_permission_page_unchanged(self, tmp_path):
        """Guards the #766 regression that dropped the Gemini buttons."""
        ctx = _make_ctx(
            args_text="pm",
            text="config:pm",
            config_path=tmp_path / "prefs.json",
            default_engine="gemini",
        )
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert msg.text.startswith("<b>📋 Approval mode</b>")
        assert "Control which tools Gemini can use" in msg.text
        assert _buttons_data(msg) == [
            "config:pm:ro",
            "config:pm:ae",
            "config:pm:ya",
            "config:pm:clr",
            "config:home",
        ]

    @pytest.mark.anyio
    async def test_unsupported_engine_lists_antigravity(self, tmp_path):
        ctx = _make_ctx(
            args_text="pm",
            text="config:pm",
            config_path=tmp_path / "prefs.json",
            default_engine="pi",
            engine_ids=("pi",),
        )
        await ConfigCommand().handle(ctx)
        assert (
            "Only available for Claude Code, Codex, Antigravity CLI and Gemini CLI."
            in _last_edit_msg(ctx).text
        )

    def test_mode_text_covers_every_valid_mode(self):
        from untether.runners.run_options import VALID_PERMISSION_MODES_BY_ENGINE
        from untether.telegram.commands._antigravity_mode_text import (
            ANTIGRAVITY_MODE_TEXT,
            ANTIGRAVITY_PM_ACTIONS,
            antigravity_mode_label,
        )

        valid = VALID_PERMISSION_MODES_BY_ENGINE["antigravity"]
        assert set(ANTIGRAVITY_MODE_TEXT) == valid
        assert set(ANTIGRAVITY_PM_ACTIONS.values()) == valid
        assert antigravity_mode_label(None) == "workspace"
        assert antigravity_mode_label("accept-edits") == "workspace"
        assert antigravity_mode_label("full") == "full access"
        for mode in ANTIGRAVITY_MODE_TEXT.values():
            assert "read-only" not in mode.hint


# ---------------------------------------------------------------------------
# Verbose sub-page
# ---------------------------------------------------------------------------


class TestVerbose:
    @pytest.mark.anyio
    async def test_verbose_page_renders(self):
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="vb", text="config:vb")
        await cmd.handle(ctx)
        assert "Verbose" in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_verbose_set_on_returns_home(self):
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="vb:on", text="config:vb:on")
        await cmd.handle(ctx)
        assert _VERBOSE_OVERRIDES.get(123) == "verbose"
        msg = _last_edit_msg(ctx)
        assert "settings" in msg.text.lower()  # Home page

    @pytest.mark.anyio
    async def test_verbose_set_off(self):
        _VERBOSE_OVERRIDES[123] = "verbose"
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="vb:off", text="config:vb:off")
        await cmd.handle(ctx)
        assert _VERBOSE_OVERRIDES.get(123) == "compact"

    @pytest.mark.anyio
    async def test_verbose_clear(self):
        _VERBOSE_OVERRIDES[123] = "verbose"
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="vb:clr", text="config:vb:clr")
        await cmd.handle(ctx)
        assert 123 not in _VERBOSE_OVERRIDES

    @pytest.mark.anyio
    async def test_verbose_has_back_button(self):
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="vb", text="config:vb")
        await cmd.handle(ctx)
        assert "config:home" in _buttons_data(_last_edit_msg(ctx))


# ---------------------------------------------------------------------------
# Engine sub-page
# ---------------------------------------------------------------------------


class TestEngine:
    @pytest.mark.anyio
    async def test_engine_page_renders(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="ag", text="config:ag", config_path=state_path)
        await cmd.handle(ctx)
        assert "engine" in _last_edit_msg(ctx).text.lower()

    @pytest.mark.anyio
    async def test_engine_shows_available(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="ag",
            text="config:ag",
            config_path=state_path,
            engine_ids=("codex", "claude", "opencode"),
        )
        await cmd.handle(ctx)
        data = _buttons_data(_last_edit_msg(ctx))
        assert "config:ag:codex" in data
        assert "config:ag:claude" in data
        assert "config:ag:opencode" in data

    @pytest.mark.anyio
    async def test_engine_page_marks_deprecated_engines(self, tmp_path):
        """Deprecated engines stay selectable but carry a warning glyph and an
        explanatory line — they are not hidden or blocked."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="ag",
            text="config:ag",
            config_path=state_path,
            engine_ids=("claude", "gemini", "amp"),
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        labels = _buttons_labels(msg)
        assert any("gemini \u26a0\ufe0f" in label for label in labels)
        assert any("amp \u26a0\ufe0f" in label for label in labels)
        # claude must NOT be marked
        assert not any("claude \u26a0\ufe0f" in label for label in labels)
        # still selectable
        data = _buttons_data(msg)
        assert "config:ag:gemini" in data
        assert "config:ag:amp" in data
        # explanatory line present
        assert "deprecated" in msg.text.lower()

    @pytest.mark.anyio
    async def test_1165_engine_page_omits_not_installed_engines(self, tmp_path):
        """A known engine whose CLI isn't installed gets no button, and the
        page says so in the startup message's wording."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="ag",
            text="config:ag",
            config_path=state_path,
            engine_ids=("codex", "claude", "amp"),
            missing=("claude", "amp"),
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        data = _buttons_data(msg)
        assert "config:ag:codex" in data
        assert "config:ag:claude" not in data
        assert "config:ag:amp" not in data
        assert "not installed: claude, amp" in msg.text
        # amp isn't offered, so there's no deprecation notice for it either.
        assert "deprecated" not in msg.text.lower()

    @pytest.mark.anyio
    async def test_1165_engine_set_refuses_not_installed_engine(self, tmp_path):
        """A stale button for an engine that's no longer installed doesn't set
        it as the chat default; the picker is shown again."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="ag:claude",
            text="config:ag:claude",
            config_path=state_path,
            missing=("claude",),
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "engine:" in msg.text.lower()
        from untether.telegram.chat_prefs import ChatPrefsStore

        assert await ChatPrefsStore(state_path).get_default_engine(123) is None

    @pytest.mark.anyio
    async def test_engine_page_no_deprecation_notice_when_none_present(self, tmp_path):
        """A host with only supported engines sees no deprecation copy."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="ag",
            text="config:ag",
            config_path=state_path,
            engine_ids=("claude", "codex"),
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "deprecated" not in msg.text.lower()
        assert not any("\u26a0\ufe0f" in label for label in _buttons_labels(msg))

    @pytest.mark.anyio
    async def test_engine_set_returns_home(self, tmp_path):
        """Setting an engine returns to home page."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="ag:claude",
            text="config:ag:claude",
            config_path=state_path,
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "settings" in msg.text.lower()  # Home page

    @pytest.mark.anyio
    async def test_engine_clear_returns_home(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="ag:claude",
            text="config:ag:claude",
            config_path=state_path,
        )
        await cmd.handle(ctx)
        ctx = _make_ctx(
            args_text="ag:clr",
            text="config:ag:clr",
            config_path=state_path,
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "settings" in msg.text.lower()

    @pytest.mark.anyio
    async def test_engine_invalid_shows_sub_page(self, tmp_path):
        """Setting an engine not in engine_ids stays on sub-page (no action taken)."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="ag:nonexistent",
            text="config:ag:nonexistent",
            config_path=state_path,
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "engine:" in msg.text.lower()

    @pytest.mark.anyio
    async def test_engine_no_config_path(self):
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="ag", text="config:ag", config_path=None)
        await cmd.handle(ctx)
        assert "Unavailable" in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_engine_buttons_packed_two_per_row(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="ag",
            text="config:ag",
            config_path=state_path,
            engine_ids=("codex", "claude", "opencode"),
        )
        await cmd.handle(ctx)
        buttons = _last_edit_msg(ctx).extra["reply_markup"]["inline_keyboard"]
        engine_rows = [
            r
            for r in buttons
            if any("config:ag:" in b.get("callback_data", "") for b in r)
            and not any("clr" in b.get("callback_data", "") for b in r)
        ]
        assert len(engine_rows) == 2  # 2+1 split


# ---------------------------------------------------------------------------
# Trigger sub-page
# ---------------------------------------------------------------------------


class TestTrigger:
    @pytest.mark.anyio
    async def test_trigger_page_renders(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="tr", text="config:tr", config_path=state_path)
        await cmd.handle(ctx)
        assert "Listen" in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_trigger_set_mentions_returns_home(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="tr:men",
            text="config:tr:men",
            config_path=state_path,
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "settings" in msg.text.lower()  # Home page

    @pytest.mark.anyio
    async def test_trigger_set_all_returns_home(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="tr:men",
            text="config:tr:men",
            config_path=state_path,
        )
        await cmd.handle(ctx)
        ctx = _make_ctx(
            args_text="tr:all",
            text="config:tr:all",
            config_path=state_path,
        )
        await cmd.handle(ctx)
        assert "settings" in _last_edit_msg(ctx).text.lower()

    @pytest.mark.anyio
    async def test_trigger_clear_returns_home(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="tr:men",
            text="config:tr:men",
            config_path=state_path,
        )
        await cmd.handle(ctx)
        ctx = _make_ctx(
            args_text="tr:clr",
            text="config:tr:clr",
            config_path=state_path,
        )
        await cmd.handle(ctx)
        assert "settings" in _last_edit_msg(ctx).text.lower()

    @pytest.mark.anyio
    async def test_trigger_no_config_path(self):
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="tr", text="config:tr", config_path=None)
        await cmd.handle(ctx)
        assert "Unavailable" in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_trigger_has_back_button(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="tr", text="config:tr", config_path=state_path)
        await cmd.handle(ctx)
        assert "config:home" in _buttons_data(_last_edit_msg(ctx))


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------


class TestRouting:
    @pytest.mark.anyio
    async def test_unknown_page_shows_home(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="xyz", text="config:xyz", config_path=state_path)
        await cmd.handle(ctx)
        assert "settings" in _last_edit_msg(ctx).text.lower()

    @pytest.mark.anyio
    async def test_returns_none(self, tmp_path):
        """Handle always returns None (message sent/edited directly)."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path)
        result = await cmd.handle(ctx)
        assert result is None

    @pytest.mark.anyio
    async def test_parse_mode_is_html(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path)
        await cmd.handle(ctx)
        assert _last_send_msg(ctx).extra["parse_mode"] == "HTML"


# ---------------------------------------------------------------------------
# Engine-aware home page transitions
# ---------------------------------------------------------------------------


class TestEngineAwareTransitions:
    @pytest.mark.anyio
    async def test_switch_to_claude_reveals_plan_mode(self, tmp_path):
        """After switching engine to claude, home page shows plan mode."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        # Set engine to claude (returns home)
        ctx = _make_ctx(
            args_text="ag:claude",
            text="config:ag:claude",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Permission mode" in msg.text
        assert "config:pm" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_switch_from_claude_hides_plan_mode(self, tmp_path):
        """After switching engine away from claude, home page hides plan mode."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        # Start with claude, switch to opencode (no permission mode)
        ctx = _make_ctx(
            args_text="ag:opencode",
            text="config:ag:opencode",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Permission mode" not in msg.text
        assert "config:pm" not in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_switch_to_codex_reveals_reasoning(self, tmp_path):
        """After switching engine to codex, home page shows reasoning."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="ag:codex",
            text="config:ag:codex",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Reasoning" in msg.text
        assert "config:rs" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_switch_to_unsupported_hides_reasoning(self, tmp_path):
        """After switching engine to one without reasoning, home page hides it."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="ag:gemini",
            text="config:ag:gemini",
            config_path=state_path,
            default_engine="codex",
            engine_ids=("codex", "gemini"),
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Reasoning" not in msg.text
        assert "config:rs" not in _buttons_data(msg)


# ---------------------------------------------------------------------------
# Project-level default engine
# ---------------------------------------------------------------------------


class TestProjectDefaultEngine:
    """Tests that /config respects project-level default_engine."""

    @pytest.mark.anyio
    async def test_home_uses_project_default_engine(self, tmp_path):
        """Home page resolves engine from project default, not global."""
        from untether.context import RunContext

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        # Project bound to this chat has default_engine="codex"
        ctx.runtime.default_context_for_chat.return_value = RunContext(
            project="codex-test"
        )
        ctx.runtime.project_default_engine.return_value = "codex"

        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Engine: <b>codex</b>" in msg.text
        # Claude Code-specific "Plan mode" label hidden; shows "Approval policy"
        assert "Permission mode" not in msg.text
        assert "Approval policy" in msg.text
        assert "config:pm" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_home_project_default_shows_default_annotation(self, tmp_path):
        """When project default matches global default, shows '(default)'."""
        from untether.context import RunContext

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        # Project also defaults to claude (same as global)
        ctx.runtime.default_context_for_chat.return_value = RunContext(
            project="claude-test"
        )
        ctx.runtime.project_default_engine.return_value = "claude"

        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Engine: <b>claude (default)</b>" in msg.text
        # Claude Code buttons should be visible
        assert "Permission mode" in msg.text
        assert "config:pm" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_home_chat_override_beats_project_default(self, tmp_path):
        """Chat-level override takes priority over project default."""
        from untether.context import RunContext
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_default_engine(123, "opencode")

        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        # Project says codex, but chat override says opencode
        ctx.runtime.default_context_for_chat.return_value = RunContext(
            project="codex-test"
        )
        ctx.runtime.project_default_engine.return_value = "codex"

        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Engine: <b>opencode</b>" in msg.text

    @pytest.mark.anyio
    async def test_planmode_guard_respects_project_default(self, tmp_path):
        """Plan mode guard uses project default, not global default."""
        from untether.context import RunContext

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="pm",
            text="config:pm",
            config_path=state_path,
            default_engine="claude",
        )
        # Project default is opencode — permission mode should be blocked
        ctx.runtime.default_context_for_chat.return_value = RunContext(
            project="opencode-test"
        )
        ctx.runtime.project_default_engine.return_value = "opencode"

        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Only available for" in msg.text

    @pytest.mark.anyio
    async def test_engine_page_shows_effective_from_project(self, tmp_path):
        """Engine sub-page Current label reflects project default."""
        from untether.context import RunContext

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="ag",
            text="config:ag",
            config_path=state_path,
            default_engine="claude",
        )
        ctx.runtime.default_context_for_chat.return_value = RunContext(
            project="pi-test"
        )
        ctx.runtime.project_default_engine.return_value = "pi"

        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Engine: <b>pi</b>" in msg.text


# ---------------------------------------------------------------------------
# Model sub-page
# ---------------------------------------------------------------------------


class TestModel:
    @pytest.mark.anyio
    async def test_model_page_renders(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="md", text="config:md", config_path=state_path)
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Model" in msg.text
        assert "default" in msg.text.lower()

    @pytest.mark.anyio
    async def test_model_shows_current_engine(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="md",
            text="config:md",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        assert "claude" in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_model_shows_override_value(self, tmp_path):
        """When a model override is set, sub-page shows it."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "codex", EngineOverrides(model="gpt-4.1-mini")
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="md",
            text="config:md",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        assert "gpt-4.1-mini" in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_model_clear_redirects_to_engine_page(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "codex", EngineOverrides(model="gpt-4.1-mini")
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="md:clr",
            text="config:md:clr",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Engine & model" in msg.text  # Redirects to merged engine page

    @pytest.mark.anyio
    async def test_model_clear_removes_override(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "codex", EngineOverrides(model="gpt-4.1-mini")
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="md:clr",
            text="config:md:clr",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)

        override = await prefs.get_engine_override(123, "codex")
        assert override is None or override.model is None

    @pytest.mark.anyio
    async def test_model_clear_preserves_other_overrides(self, tmp_path):
        """Clearing model preserves reasoning and permission_mode."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123,
            "codex",
            EngineOverrides(model="gpt-4.1", reasoning="high"),
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="md:clr",
            text="config:md:clr",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)

        override = await prefs.get_engine_override(123, "codex")
        assert override is not None
        assert override.model is None
        assert override.reasoning == "high"

    @pytest.mark.anyio
    async def test_model_no_config_path(self):
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="md", text="config:md", config_path=None)
        await cmd.handle(ctx)
        assert "Unavailable" in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_model_has_back_button(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="md", text="config:md", config_path=state_path)
        await cmd.handle(ctx)
        assert "config:home" in _buttons_data(_last_edit_msg(ctx))

    @pytest.mark.anyio
    async def test_model_has_clear_button(self, tmp_path):
        """Model page redirects to engine page which has a clear model button."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="md", text="config:md", config_path=state_path)
        await cmd.handle(ctx)
        assert "config:ag:md_clr" in _buttons_data(_last_edit_msg(ctx))

    @pytest.mark.anyio
    async def test_home_shows_model_label(self, tmp_path):
        """Model label always appears on home page."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path)
        await cmd.handle(ctx)
        assert "Model" in _last_send_msg(ctx).text

    @pytest.mark.anyio
    async def test_home_shows_engine_model_button(self, tmp_path):
        """Engine & model button appears on home page (merged from separate buttons)."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path)
        await cmd.handle(ctx)
        assert "config:ag" in _buttons_data(_last_send_msg(ctx))

    @pytest.mark.anyio
    async def test_home_model_shows_override(self, tmp_path):
        """Home page model label shows override value when set."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(123, "codex", EngineOverrides(model="o4-mini"))

        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="codex")
        await cmd.handle(ctx)
        assert "o4-mini" in _last_send_msg(ctx).text


# ---------------------------------------------------------------------------
# Reasoning sub-page
# ---------------------------------------------------------------------------


def _seed_codex_catalogue() -> None:
    from tests.test_codex_reads import seed_catalogue

    seed_catalogue()


def _codex_page_ctx(tmp_path, monkeypatch, *, fail: bool = False) -> MagicMock:
    """A Reasoning page open on Codex whose catalogue read returns the
    0.171.0 Pro fixture (or fails)."""
    from tests.test_codex_reads import fixture_catalogue
    from untether.runners import codex_reads
    from untether.runners.codex import CodexRunner

    calls: list[str | None] = []
    max_ages: list[float | None] = []

    async def get_catalogue(runner, cwd, *, max_age_s=None):
        calls.append(cwd)
        max_ages.append(max_age_s)
        if fail:
            raise codex_reads.CodexReadError("timeout")
        return fixture_catalogue()

    monkeypatch.setattr(codex_reads, "get_catalogue", get_catalogue)
    ctx = _make_ctx(
        args_text="rs",
        text="config:rs",
        config_path=tmp_path / "prefs.json",
        default_engine="codex",
    )
    ctx.runtime.resolve_runner.return_value.runner = CodexRunner(
        codex_cmd="codex", extra_args=[]
    )
    ctx.runtime.resolve_run_cwd.return_value = None
    ctx.catalogue_calls = calls
    ctx.catalogue_max_ages = max_ages
    return ctx


class TestCodexReasoningCatalogue:
    """#846: the Codex Reasoning page from Codex's own model/list + config."""

    @pytest.mark.anyio
    async def test_config_model_lists_six_levels_with_codex_descriptions(
        self, tmp_path, monkeypatch
    ):
        ctx = _codex_page_ctx(tmp_path, monkeypatch)
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert ctx.catalogue_calls  # read on page open
        # #1412 item 3: the page re-reads a catalogue older than 60 s.
        assert ctx.catalogue_max_ages == [60.0]
        assert "Model: <b>gpt-6.1-sol</b> (from your Codex config)" in msg.text
        assert "Current: <b>default (low)</b>" in msg.text
        assert "• <b>low</b> — Fast responses with lighter reasoning" in msg.text
        assert (
            "• <b>ultra</b> — Maximum reasoning with automatic task delegation"
            " (Codex may start sub-agents)" in msg.text
        )
        # Codex's descriptions replace the fixed ones; no level is listed twice.
        assert "most thorough (slowest)" not in msg.text
        assert "deepest thinking" not in msg.text
        assert msg.text.count("• <b>max</b>") == 1
        buttons = [
            d
            for d in _buttons_data(msg)
            if d.startswith("config:rs:") and d != "config:rs:clr"
        ]
        assert buttons == [
            "config:rs:low",
            "config:rs:med",
            "config:rs:hi",
            "config:rs:xhi",
            "config:rs:max",
            "config:rs:ult",
        ]
        assert all(len(d.encode()) <= 64 for d in buttons)

    @pytest.mark.anyio
    async def test_model_without_ultra_has_five_and_ignores_a_saved_ultra(
        self, tmp_path, monkeypatch
    ):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        prefs = ChatPrefsStore(resolve_prefs_path(tmp_path / "prefs.json"))
        await prefs.set_engine_override(
            123, "codex", EngineOverrides(model="gpt-6-luna", reasoning="ultra")
        )
        ctx = _codex_page_ctx(tmp_path, monkeypatch)
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Model: <b>gpt-6-luna</b> (this chat)" in msg.text
        assert "ultra isn't available for this model" in msg.text
        assert "config:rs:ult" not in _buttons_data(msg)
        assert "config:rs:max" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_model_with_persistent_shows_it_and_the_tap_saves(
        self, tmp_path, monkeypatch
    ):
        """#1664: codex-cli 0.177.3's gpt-6.3-astra lists `persistent` after
        ultra; it gets a seventh button, Codex's description plus Untether's
        note, and the tap is saved (refused on a model without it)."""
        from tests.test_codex_reads import fixture_catalogue, seed_catalogue
        from untether.runners import codex_reads
        from untether.telegram.chat_prefs import shared_prefs_store
        from untether.telegram.engine_overrides import EngineOverrides

        astra = codex_reads.ModelInfo(
            levels=codex_reads.CODEX_REASONING_VOCAB,
            descriptions={"persistent": "Keep working on long-running tasks"},
            default_level="low",
        )
        prefs = shared_prefs_store(tmp_path / "prefs.json")
        await prefs.set_engine_override(
            123, "codex", EngineOverrides(model="gpt-6.3-astra")
        )
        ctx = _codex_page_ctx(tmp_path, monkeypatch)

        async def get_catalogue(runner, cwd, *, max_age_s=None):
            catalogue = fixture_catalogue()
            catalogue.models["gpt-6.3-astra"] = astra
            return catalogue

        monkeypatch.setattr(codex_reads, "get_catalogue", get_catalogue)
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert (
            "• <b>persistent</b> — Keep working on long-running tasks"
            " (a run can go on for hours)" in msg.text
        )
        assert _buttons_data(msg)[6] == "config:rs:per"

        seed_catalogue().models["gpt-6.3-astra"] = astra
        tap = _make_ctx(
            args_text="rs:per",
            text="config:rs:per",
            config_path=tmp_path / "prefs.json",
            default_engine="codex",
        )
        await ConfigCommand().handle(tap)
        override = await prefs.get_engine_override(123, "codex")
        assert override is not None and override.reasoning == "persistent"
        await prefs.set_engine_override(
            123, "codex", EngineOverrides(model="gpt-6.1-sol")
        )
        await ConfigCommand().handle(tap)
        override = await prefs.get_engine_override(123, "codex")
        assert override is not None and override.reasoning is None
        assert ConfigCommand.early_answer_toast("rs:per") == "Reasoning: persistent"

    @pytest.mark.anyio
    async def test_read_failure_falls_back_to_the_usual_four(
        self, tmp_path, monkeypatch
    ):
        ctx = _codex_page_ctx(tmp_path, monkeypatch, fail=True)
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Couldn't ask Codex which levels this model supports" in msg.text
        assert "config:rs:max" not in _buttons_data(msg)
        assert "config:rs:xhi" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_codex_default_when_config_sets_no_model(self, tmp_path, monkeypatch):
        import dataclasses

        from tests.test_codex_reads import fixture_catalogue
        from untether.runners import codex_reads

        catalogue = dataclasses.replace(
            fixture_catalogue(), config=codex_reads.ConfigInfo(None, None, None)
        )
        ctx = _codex_page_ctx(tmp_path, monkeypatch)

        async def get_catalogue(runner, cwd, **_kw):
            return catalogue

        monkeypatch.setattr(codex_reads, "get_catalogue", get_catalogue)
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Model: <b>gpt-6.2-sol</b> (Codex default)" in msg.text
        assert "Current: <b>default (low)</b>" in msg.text

    @pytest.mark.anyio
    async def test_button_tap_uses_the_hour_cache(self, tmp_path, monkeypatch):
        """A tap accepts any cached read (None: the 1 h cache), so it only
        asks Codex when nothing is cached (#1700)."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        ctx = _codex_page_ctx(tmp_path, monkeypatch)
        ctx.args_text = "rs:max"
        ctx.text = "config:rs:max"
        ctx.callback_query_id = "cb-max"
        await ConfigCommand().handle(ctx)
        assert ctx.catalogue_max_ages == [None]
        prefs = ChatPrefsStore(resolve_prefs_path(tmp_path / "prefs.json"))
        override = await prefs.get_engine_override(123, "codex")
        assert override is not None and override.reasoning == "max"
        assert ConfigCommand.pop_late_toast("cb-max") == "Reasoning: max"

    @pytest.mark.anyio
    @pytest.mark.parametrize("why", ["model_lacks_it", "unlisted_model", "read_failed"])
    async def test_1700_stale_tap_with_a_cold_catalogue_saves_nothing(
        self, tmp_path, monkeypatch, why
    ):
        """#1670: with nothing cached, a tap used to be checked against the
        whole vocabulary, so `persistent` was saved and then ignored."""
        from untether.telegram.chat_prefs import shared_prefs_store
        from untether.telegram.engine_overrides import EngineOverrides

        ctx = _codex_page_ctx(tmp_path, monkeypatch, fail=why == "read_failed")
        prefs = shared_prefs_store(tmp_path / "prefs.json")
        if why == "unlisted_model":
            await prefs.set_engine_override(
                123, "codex", EngineOverrides(model="my-proxy-model")
            )
        ctx.args_text = "rs:per"
        ctx.text = "config:rs:per"
        ctx.callback_query_id = "cb-per"
        assert ConfigCommand.defers_answer("rs:per")
        await ConfigCommand().handle(ctx)
        override = await prefs.get_engine_override(123, "codex")
        assert override is None or override.reasoning is None
        assert (
            ConfigCommand.pop_late_toast("cb-per")
            == "persistent isn't available for this model."
        )
        # The levels there are, from the page itself.
        data = _buttons_data(_last_edit_msg(ctx))
        assert "config:rs:xhi" in data and "config:rs:per" not in data


class TestReasoning:
    @pytest.mark.anyio
    async def test_reasoning_page_renders(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs",
            text="config:rs",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Reasoning" in msg.text
        assert "config:rs:low" in _buttons_data(msg)
        # #416: Codex `minimal` is retired.
        assert "config:rs:min" not in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_reasoning_shows_codex_levels(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs",
            text="config:rs",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        data = _buttons_data(msg)
        assert "config:rs:low" in data
        assert "config:rs:med" in data
        assert "config:rs:hi" in data
        assert "config:rs:xhi" in data
        assert "config:rs:min" not in data
        assert "config:rs:max" not in data
        assert "minimal" not in msg.text

    @pytest.mark.anyio
    async def test_reasoning_shows_claude_levels(self, tmp_path):
        """Claude Code engine shows low/medium/high/xhigh/max (no minimal).

        `xhigh` was added alongside Opus 4.7 — see #351. Codex already
        supported `xhigh` since #272; Claude picks it up here.
        """
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs",
            text="config:rs",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        data = _buttons_data(_last_edit_msg(ctx))
        assert "config:rs:low" in data
        assert "config:rs:med" in data
        assert "config:rs:hi" in data
        assert "config:rs:xhi" in data
        assert "config:rs:max" in data
        assert "config:rs:min" not in data

    @pytest.mark.anyio
    async def test_reasoning_set_returns_home(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs:hi",
            text="config:rs:hi",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "settings" in msg.text.lower()

    @pytest.mark.anyio
    async def test_reasoning_set_persists(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs:med",
            text="config:rs:med",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)

        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "codex")
        assert override is not None
        assert override.reasoning == "medium"

    @pytest.mark.anyio
    async def test_reasoning_set_all_levels(self, tmp_path):
        """Reasoning levels persist correctly for each engine. Codex and
        Claude support different level sets; the validator (#309) rejects
        cross-engine mismatches like `rs:max` on codex."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        per_engine: dict[str, dict[str, str]] = {
            "codex": {
                "low": "low",
                "med": "medium",
                "hi": "high",
                "xhi": "xhigh",
            },
            "claude": {
                "low": "low",
                "med": "medium",
                "hi": "high",
                "xhi": "xhigh",
                "max": "max",
            },
        }

        for engine, expected in per_engine.items():
            state_path = tmp_path / f"prefs-{engine}.json"
            for action, level in expected.items():
                cmd = ConfigCommand()
                ctx = _make_ctx(
                    args_text=f"rs:{action}",
                    text=f"config:rs:{action}",
                    config_path=state_path,
                    default_engine=engine,
                )
                await cmd.handle(ctx)
                prefs = ChatPrefsStore(resolve_prefs_path(state_path))
                override = await prefs.get_engine_override(123, engine)
                assert override is not None, f"{engine}/rs:{action} did not persist"
                assert override.reasoning == level, (
                    f"{engine}/rs:{action} should set {level}"
                )

    @pytest.mark.anyio
    async def test_reasoning_set_ultra_rejected_for_a_model_without_it(self, tmp_path):
        """#309 regression, per model since #846: crafted `rs:ult` for a Codex
        model whose catalogue entry has no `ultra` is rejected, not persisted."""
        from untether.telegram.chat_prefs import shared_prefs_store
        from untether.telegram.engine_overrides import EngineOverrides

        _seed_codex_catalogue()
        state_path = tmp_path / "prefs.json"
        # The command's own store: a second store can miss a write in the same mtime tick.
        prefs = shared_prefs_store(state_path)
        await prefs.set_engine_override(
            123, "codex", EngineOverrides(model="gpt-6-luna")
        )
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs:ult",
            text="config:rs:ult",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        override = await prefs.get_engine_override(123, "codex")
        assert override is not None and override.reasoning is None
        # The same tap on a model that lists it is saved.
        await prefs.set_engine_override(
            123, "codex", EngineOverrides(model="gpt-6.1-sol")
        )
        await cmd.handle(ctx)
        override = await prefs.get_engine_override(123, "codex")
        assert override is not None and override.reasoning == "ultra"

    @pytest.mark.anyio
    async def test_reasoning_set_min_rejected_for_codex(self, tmp_path):
        """#416: a stale `config:rs:min` (a pre-upgrade /config message)
        persists nothing and re-renders the Reasoning page."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs:min",
            text="config:rs:min",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "codex")
        assert override is None or override.reasoning != "minimal"
        data = _buttons_data(_last_edit_msg(ctx))
        assert "config:rs:low" in data
        assert "config:rs:min" not in data

    @pytest.mark.anyio
    async def test_reasoning_page_stale_minimal_pref(self, tmp_path):
        """#416: a saved `minimal` shows as the default it runs on, with no
        button checked."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "codex", EngineOverrides(reasoning="minimal")
        )
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs",
            text="config:rs",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "minimal not supported" in msg.text
        assert "Current: <b>default" in msg.text
        assert not any("✓" in label for label in _buttons_labels(msg))

    @pytest.mark.anyio
    async def test_home_stale_minimal_pref_shows_default(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "codex", EngineOverrides(reasoning="minimal")
        )
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="codex")
        await cmd.handle(ctx)
        text = _last_send_msg(ctx).text
        assert "Reasoning: <b>default</b>" in text
        assert "minimal not supported" in text

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "engine", ["claude", "codex", "antigravity", "pi", "opencode"]
    )
    async def test_reasoning_page_renders_every_allowed_level(self, tmp_path, engine):
        """Guards the `_LEVEL_BUTTON_MAP[level]` lookup against tuple edits."""
        from untether.telegram.engine_overrides import (
            REASONING_SUPPORTED_ENGINES,
            allowed_reasoning_levels,
        )

        assert engine in REASONING_SUPPORTED_ENGINES
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs",
            text="config:rs",
            config_path=tmp_path / "prefs.json",
            default_engine=engine,
        )
        await cmd.handle(ctx)
        level_buttons = [
            d
            for d in _buttons_data(_last_edit_msg(ctx))
            if d.startswith("config:rs:") and d != "config:rs:clr"
        ]
        if engine == "codex":
            # #846: no Codex catalogue here, so the usual four.
            from untether.telegram.engine_overrides import CODEX_FALLBACK_LEVELS

            assert len(level_buttons) == len(CODEX_FALLBACK_LEVELS)
        elif engine == "antigravity":
            # #1475: no agy runner here, so no probe: the usual three.
            from untether.telegram.engine_overrides import AGY_FALLBACK_LEVELS

            assert len(level_buttons) == len(AGY_FALLBACK_LEVELS)
        else:
            assert len(level_buttons) == len(allowed_reasoning_levels(engine))

    def test_reasoning_supported_engines_all_parametrised(self):
        from untether.telegram.engine_overrides import REASONING_SUPPORTED_ENGINES

        assert set(REASONING_SUPPORTED_ENGINES) == {
            "claude",
            "codex",
            "antigravity",
            "pi",
            "opencode",
        }

    @pytest.mark.anyio
    async def test_reasoning_page_pi_levels(self, tmp_path):
        """#1519: Pi's own `--thinking` levels, including off and minimal."""
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs",
            text="config:rs",
            config_path=tmp_path / "prefs.json",
            default_engine="pi",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        data = _buttons_data(msg)
        assert "config:rs:off" in data
        assert "config:rs:mini" in data
        assert "config:rs:max" in data
        assert "Thinking" in msg.text

    @pytest.mark.anyio
    async def test_reasoning_set_minimal_for_pi(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs:mini",
            text="config:rs:mini",
            config_path=state_path,
            default_engine="pi",
        )
        await cmd.handle(ctx)
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "pi")
        assert override is not None and override.reasoning == "minimal"

    @pytest.mark.anyio
    async def test_reasoning_page_opencode_custom_variant(self, tmp_path):
        """#1519: a provider-specific variant set via /reasoning shows as
        current (not ignored), escaped, with the provider-specific note."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "opencode", EngineOverrides(reasoning="think<deep>")
        )
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs",
            text="config:rs",
            config_path=state_path,
            default_engine="opencode",
        )
        await cmd.handle(ctx)
        text = _last_edit_msg(ctx).text
        assert "Current: <b>think&lt;deep&gt;</b>" in text
        assert "depend on the provider and model" in text

    @pytest.mark.anyio
    async def test_reasoning_clear_returns_home(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(123, "codex", EngineOverrides(reasoning="high"))

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs:clr",
            text="config:rs:clr",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "settings" in msg.text.lower()

    @pytest.mark.anyio
    async def test_reasoning_clear_removes_override(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(123, "codex", EngineOverrides(reasoning="high"))

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs:clr",
            text="config:rs:clr",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)

        override = await prefs.get_engine_override(123, "codex")
        assert override is None or override.reasoning is None

    @pytest.mark.anyio
    async def test_reasoning_clear_preserves_model(self, tmp_path):
        """Clearing reasoning preserves model override."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123,
            "codex",
            EngineOverrides(model="gpt-4.1", reasoning="high"),
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs:clr",
            text="config:rs:clr",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)

        override = await prefs.get_engine_override(123, "codex")
        assert override is not None
        assert override.model == "gpt-4.1"
        assert override.reasoning is None

    @pytest.mark.anyio
    async def test_reasoning_guard_unsupported_engine(self, tmp_path):
        """Reasoning page shows guard message for unsupported engines."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs",
            text="config:rs",
            config_path=state_path,
            default_engine="gemini",
            engine_ids=("gemini", "claude"),
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Only available for engines" in msg.text
        assert "config:home" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_reasoning_no_config_path(self):
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="rs", text="config:rs", config_path=None)
        await cmd.handle(ctx)
        assert "Unavailable" in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_reasoning_has_back_button(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs",
            text="config:rs",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        assert "config:home" in _buttons_data(_last_edit_msg(ctx))

    @pytest.mark.anyio
    async def test_reasoning_checkmark_on_active(self, tmp_path):
        """Active reasoning level shows checkmark."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(123, "codex", EngineOverrides(reasoning="high"))

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs",
            text="config:rs",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        labels = _buttons_labels(_last_edit_msg(ctx))
        assert any("✓" in label and "High" in label for label in labels)

    @pytest.mark.anyio
    async def test_reasoning_default_label_shows_engine_level(self, tmp_path):
        """When no override is set, shows resolved default from engine settings."""
        import json

        state_path = tmp_path / "prefs.json"
        fake_claude_dir = tmp_path / ".claude"
        fake_claude_dir.mkdir()
        (fake_claude_dir / "settings.json").write_text(
            json.dumps({"effortLevel": "high"})
        )

        from unittest.mock import patch

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs",
            text="config:rs",
            config_path=state_path,
            default_engine="claude",
        )
        with patch("pathlib.Path.home", return_value=tmp_path):
            await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "default (high)" in msg.text

    @pytest.mark.anyio
    async def test_reasoning_default_label_fallback(self, tmp_path):
        """When engine default is unreadable, shows plain 'default'."""
        state_path = tmp_path / "prefs.json"

        from unittest.mock import patch

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rs",
            text="config:rs",
            config_path=state_path,
            default_engine="claude",
        )
        # No settings file exists at tmp_path/.claude/settings.json
        with patch("pathlib.Path.home", return_value=tmp_path):
            await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "default" in msg.text
        assert "default (" not in msg.text

    @pytest.mark.anyio
    async def test_home_shows_reasoning_for_codex(self, tmp_path):
        """Reasoning label and button visible when engine is codex."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Reasoning" in msg.text
        assert "config:rs" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_home_shows_reasoning_for_claude(self, tmp_path):
        """Effort label and button visible when engine is claude."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Effort" in msg.text
        assert "config:rs" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_home_reasoning_shows_override(self, tmp_path):
        """Home page reasoning label shows override value when set."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "codex", EngineOverrides(reasoning="medium")
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="codex")
        await cmd.handle(ctx)
        assert "medium" in _last_send_msg(ctx).text


# ---------------------------------------------------------------------------
# Reasoning toasts
# ---------------------------------------------------------------------------


class TestAntigravityEffortPage:
    """#558 phase 05 (D29): agy's Effort page asks agy which levels the
    chat's model supports (a zero-token ``-p /effort`` probe, stubbed here)."""

    @staticmethod
    def _ctx(tmp_path, action: str | None = None, *, toml_model: str | None = None):
        args = "rs" if action is None else f"rs:{action}"
        ctx = _make_ctx(
            args_text=args,
            text=f"config:{args}",
            config_path=tmp_path / "prefs.json",
            default_engine="antigravity",
            engine_ids=("antigravity", "claude"),
        )
        runner = ctx.runtime.resolve_runner.return_value.runner
        runner.command.return_value = "agy-under-test"
        runner.model = toml_model
        return ctx

    @staticmethod
    def _stub(monkeypatch, data=None, *, error: str | None = None) -> list:
        from untether.utils import antigravity_quota

        calls: list = []

        async def probe(runner, model):
            calls.append(model)
            if error is not None:
                raise antigravity_quota.AgySlashError(error)
            return data

        monkeypatch.setattr(antigravity_quota, "_probe_model_efforts", probe)
        antigravity_quota.clear_effort_cache()
        return calls

    @staticmethod
    async def _set(tmp_path, **fields):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        prefs = ChatPrefsStore(resolve_prefs_path(tmp_path / "prefs.json"))
        await prefs.set_engine_override(123, "antigravity", EngineOverrides(**fields))

    @staticmethod
    async def _override(tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        prefs = ChatPrefsStore(resolve_prefs_path(tmp_path / "prefs.json"))
        return await prefs.get_engine_override(123, "antigravity")

    @pytest.mark.anyio
    async def test_antigravity_reasoning_page_default_model(
        self, tmp_path, monkeypatch
    ):
        calls = self._stub(
            monkeypatch,
            {
                "adjustable": True,
                "current": "high",
                "available": ["low", "medium", "high"],
            },
        )
        ctx = self._ctx(tmp_path)
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "<b>🧠 Effort</b>" in msg.text
        assert "Model: <b>agy default</b> · supports low, medium, high" in msg.text
        assert _buttons_labels(msg) == [
            "Low",
            "Medium",
            "High",
            "Clear override",
            "← Back",
        ]
        assert "config:rs:xhi" not in _buttons_data(msg)
        assert "config:rs:max" not in _buttons_data(msg)
        assert calls == [None]
        # A second page open uses the cache: no new probe.
        await ConfigCommand().handle(self._ctx(tmp_path))
        assert calls == [None]

    @pytest.mark.anyio
    async def test_1475_antigravity_reasoning_page_offers_xhigh(
        self, tmp_path, monkeypatch
    ):
        """#1475: agy 1.5.25's default model (Gemini 4 Neon) takes xhigh, so
        the page offers it, and a stored xhigh is kept and ticked."""
        self._stub(
            monkeypatch,
            {
                "adjustable": True,
                "current": "high",
                "available": ["low", "medium", "high", "xhigh"],
            },
        )
        await self._set(tmp_path, reasoning="xhigh")
        ctx = self._ctx(tmp_path)
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "supports low, medium, high, xhigh" in msg.text
        assert "config:rs:xhi" in _buttons_data(msg)
        assert "config:rs:max" not in _buttons_data(msg)
        assert "Current: <b>xhigh</b>" in msg.text

    @pytest.mark.anyio
    async def test_antigravity_reasoning_page_filters_by_model(
        self, tmp_path, monkeypatch
    ):
        calls = self._stub(
            monkeypatch,
            {"adjustable": True, "current": "high", "available": ["low", "high"]},
        )
        await self._set(tmp_path, model="gemini-3.1-pro", reasoning="medium")
        ctx = self._ctx(tmp_path)
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert _buttons_labels(msg) == ["Low", "High", "Clear override", "← Back"]
        assert "Model: <b>gemini-3.1-pro</b> · supports low, high" in msg.text
        # The stored level this model can't use is named, not ticked.
        assert "medium isn't available for this model" in msg.text
        assert calls == ["gemini-3.1-pro"]

    @pytest.mark.anyio
    async def test_antigravity_reasoning_page_uses_toml_model(
        self, tmp_path, monkeypatch
    ):
        calls = self._stub(monkeypatch, {"adjustable": False})
        ctx = self._ctx(tmp_path, toml_model="gpt-oss-120b")
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert calls == ["gpt-oss-120b"]
        assert _buttons_labels(msg) == ["Clear override", "← Back"]
        assert "Model: <b>gpt-oss-120b</b> · fixed effort" in msg.text

    @pytest.mark.anyio
    async def test_antigravity_reasoning_page_probe_failure_falls_back(
        self, tmp_path, monkeypatch
    ):
        self._stub(monkeypatch, error="timeout")
        ctx = self._ctx(tmp_path)
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert _buttons_labels(msg) == [
            "Low",
            "Medium",
            "High",
            "Clear override",
            "← Back",
        ]
        assert (
            "Couldn't ask agy which levels this model supports — showing the"
            " usual three" in msg.text
        )

    @pytest.mark.anyio
    async def test_antigravity_reasoning_page_escapes_model_id(
        self, tmp_path, monkeypatch
    ):
        self._stub(monkeypatch, error="timeout")
        await self._set(tmp_path, model="<b>x</b>&y")
        ctx = self._ctx(tmp_path)
        await ConfigCommand().handle(ctx)
        text = _last_edit_msg(ctx).text
        assert "&lt;b&gt;x&lt;/b&gt;&amp;y" in text
        assert "<b>x</b>&y" not in text

    @pytest.mark.anyio
    async def test_antigravity_effort_setter_keeps_other_overrides(
        self, tmp_path, monkeypatch
    ):
        """#903: the setter goes through ``with_override``; a tap after the
        page was opened uses its probe."""
        calls = self._stub(
            monkeypatch, {"adjustable": True, "available": ["low", "high"]}
        )
        await self._set(tmp_path, model="gemini-3.8-flash", permission_mode="full")
        await ConfigCommand().handle(self._ctx(tmp_path, "hi"))
        override = await self._override(tmp_path)
        assert override.reasoning == "high"
        assert override.model == "gemini-3.8-flash"
        assert override.permission_mode == "full"
        # ultra isn't an agy level, and this model lacks medium (#1700): a
        # crafted or stale tap stores nothing.
        for action in ("ult", "med"):
            await ConfigCommand().handle(self._ctx(tmp_path, action))
            assert (await self._override(tmp_path)).reasoning == "high"
        assert calls == ["gemini-3.8-flash"]

    def test_antigravity_model_hint_static(self):
        from untether.telegram.commands.config import _engine_model_hint

        hint = _engine_model_hint("antigravity")
        assert hint.startswith("agy default")
        assert "agy models" in hint

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("engine", "label", "buttons"),
        [
            ("claude", "Effort", ["Low", "Medium", "High", "Xhigh", "Max"]),
            ("codex", "Reasoning", ["Low", "Medium", "High", "Xhigh"]),
        ],
    )
    async def test_codex_and_claude_reasoning_pages_unchanged(
        self, tmp_path, monkeypatch, engine, label, buttons
    ):
        calls = self._stub(monkeypatch, error="must_not_run")
        ctx = _make_ctx(
            args_text="rs",
            text="config:rs",
            config_path=tmp_path / "prefs.json",
            default_engine=engine,
        )
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert f"<b>🧠 {label}</b>" in msg.text
        assert _buttons_labels(msg) == [*buttons, "Clear override", "← Back"]
        assert "Model:" not in msg.text
        assert "agy" not in msg.text
        assert calls == []


class TestReasoningToasts:
    def test_toast_reasoning_minimal_removed(self):
        # #416: no toast for the retired `min` action.
        assert ConfigCommand.early_answer_toast("rs:min") is None

    def test_toast_reasoning_pi_levels(self):
        # #1519: Pi off / minimal.
        assert ConfigCommand.early_answer_toast("rs:off") == "Reasoning: off"
        assert ConfigCommand.early_answer_toast("rs:mini") == "Reasoning: minimal"

    def test_toast_reasoning_low(self):
        assert ConfigCommand.early_answer_toast("rs:low") == "Reasoning: low"

    def test_toast_reasoning_medium(self):
        assert ConfigCommand.early_answer_toast("rs:med") == "Reasoning: medium"

    def test_toast_reasoning_high(self):
        assert ConfigCommand.early_answer_toast("rs:hi") == "Reasoning: high"

    def test_toast_reasoning_xhigh(self):
        assert ConfigCommand.early_answer_toast("rs:xhi") == "Reasoning: xhigh"

    def test_toast_reasoning_clear(self):
        assert ConfigCommand.early_answer_toast("rs:clr") == "Reasoning: cleared"

    def test_toast_model_clear(self):
        assert ConfigCommand.early_answer_toast("md:clr") == "Model: cleared"


# ---------------------------------------------------------------------------
# Ask questions sub-page
# ---------------------------------------------------------------------------


class TestAskQuestions:
    @pytest.mark.anyio
    async def test_ask_questions_page_renders(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="aq",
            text="config:aq",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Ask mode" in msg.text
        # Toggle row: default on -> shows toggle-off button and clear
        assert "config:aq:off" in _buttons_data(msg)
        assert "config:aq:clr" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_ask_questions_set_on(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="aq:on",
            text="config:aq:on",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "settings" in msg.text.lower()

        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "claude")
        assert override is not None
        assert override.ask_questions is True

    @pytest.mark.anyio
    async def test_ask_questions_set_off(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="aq:off",
            text="config:aq:off",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)

        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "claude")
        assert override is not None
        assert override.ask_questions is False

    @pytest.mark.anyio
    async def test_ask_questions_clear(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "claude", EngineOverrides(ask_questions=True)
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="aq:clr",
            text="config:aq:clr",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)

        override = await prefs.get_engine_override(123, "claude")
        assert override is None or override.ask_questions is None

    @pytest.mark.anyio
    async def test_ask_questions_preserves_model(self, tmp_path):
        """Setting ask_questions should preserve model override."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(123, "claude", EngineOverrides(model="sonnet"))

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="aq:on",
            text="config:aq:on",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)

        override = await prefs.get_engine_override(123, "claude")
        assert override is not None
        assert override.model == "sonnet"
        assert override.ask_questions is True

    @pytest.mark.anyio
    async def test_ask_questions_guard_non_claude(self, tmp_path):
        """Ask questions page shows guard message for non-Claude Code engines."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="aq",
            text="config:aq",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Available for Claude Code" in msg.text
        assert "untether agy-gate install" in msg.text  # #980

    @pytest.mark.anyio
    async def test_ask_questions_page_for_antigravity_with_gate(
        self, tmp_path, monkeypatch
    ):
        """#980: Ask mode is capability-driven — Antigravity gets the page
        (and the home rows) once Untether's agy plugin is installed."""
        from untether.antigravity import gate_plugin

        def ctx_for(args: str) -> MagicMock:
            return _make_ctx(
                args_text=args,
                text=f"config:{args}" if args else "/config",
                config_path=tmp_path / "prefs.json",
                engine_ids=("codex", "claude", "antigravity"),
                default_engine="antigravity",
            )

        ctx = ctx_for("aq")
        await ConfigCommand().handle(ctx)
        assert "Available for Claude Code" in _last_edit_msg(ctx).text
        monkeypatch.setattr(gate_plugin, "installed_ready", lambda: True)
        ctx = ctx_for("aq")
        await ConfigCommand().handle(ctx)
        assert "config:aq:on" in _buttons_data(_last_edit_msg(ctx))
        home = ctx_for("")
        await ConfigCommand().handle(home)
        data = _buttons_data(_last_send_msg(home))
        assert {"config:aq", "config:gt", "config:fu"} <= set(data)

    @pytest.mark.anyio
    async def test_ask_questions_no_config_path(self):
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="aq", text="config:aq", config_path=None)
        await cmd.handle(ctx)
        assert "Unavailable" in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_ask_questions_shown_on_home_for_claude(self, tmp_path):
        """Ask button should appear on home page when engine is Claude Code."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Ask mode:" in msg.text
        assert "config:aq" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_ask_questions_hidden_on_home_for_codex(self, tmp_path):
        """Ask button should NOT appear on home page when engine is Codex."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="codex")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Ask mode:" not in msg.text
        assert "config:aq" not in _buttons_data(msg)


# ---------------------------------------------------------------------------
# Ask questions toasts
# ---------------------------------------------------------------------------


class TestAskQuestionsToasts:
    def test_toast_ask_on(self):
        assert ConfigCommand.early_answer_toast("aq:on") == "Ask mode: on"

    def test_toast_ask_off(self):
        assert ConfigCommand.early_answer_toast("aq:off") == "Ask mode: off"

    def test_toast_ask_clear(self):
        assert ConfigCommand.early_answer_toast("aq:clr") == "Ask mode: cleared"


# ---------------------------------------------------------------------------
# Diff preview toggle
# ---------------------------------------------------------------------------


class TestDiffPreview:
    @pytest.mark.anyio
    async def test_diff_preview_page_renders(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="dp",
            text="config:dp",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Diff preview" in msg.text
        # Toggle row: default off -> shows toggle-on button and clear
        assert "config:dp:on" in _buttons_data(msg)
        assert "config:dp:clr" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_diff_preview_set_on(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="dp:on",
            text="config:dp:on",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "settings" in msg.text.lower()

        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "claude")
        assert override is not None
        assert override.diff_preview is True

    @pytest.mark.anyio
    async def test_diff_preview_set_off(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="dp:off",
            text="config:dp:off",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)

        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "claude")
        assert override is not None
        assert override.diff_preview is False

    @pytest.mark.anyio
    async def test_diff_preview_clear(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "claude", EngineOverrides(diff_preview=True)
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="dp:clr",
            text="config:dp:clr",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)

        override = await prefs.get_engine_override(123, "claude")
        assert override is None or override.diff_preview is None

    @pytest.mark.anyio
    async def test_diff_preview_preserves_model(self, tmp_path):
        """Setting diff_preview should preserve model override."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(123, "claude", EngineOverrides(model="sonnet"))

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="dp:off",
            text="config:dp:off",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)

        override = await prefs.get_engine_override(123, "claude")
        assert override is not None
        assert override.model == "sonnet"
        assert override.diff_preview is False

    @pytest.mark.anyio
    async def test_diff_preview_guard_non_claude(self, tmp_path):
        """Diff preview page shows guard message for non-Claude Code engines."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="dp",
            text="config:dp",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Available for Claude Code" in msg.text

    @pytest.mark.anyio
    async def test_1090_diff_preview_for_antigravity_with_gate(
        self, tmp_path, monkeypatch
    ):
        """#1090: Antigravity gets Diff preview wherever Ask me can run
        (Untether's agy plugin installed); the page says it only changes Ask
        me's cards, and the override is stored for the antigravity engine."""
        from untether.antigravity import gate_plugin
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"

        def ctx_for(args: str) -> MagicMock:
            return _make_ctx(
                args_text=args,
                text=f"config:{args}" if args else "/config",
                config_path=state_path,
                engine_ids=("codex", "claude", "antigravity"),
                default_engine="antigravity",
            )

        home = ctx_for("")
        await ConfigCommand().handle(home)
        assert "Diff preview:" not in _last_send_msg(home).text
        assert "config:dp" not in _buttons_data(_last_send_msg(home))
        ctx = ctx_for("dp")
        await ConfigCommand().handle(ctx)
        assert "untether agy-gate install" in _last_edit_msg(ctx).text

        monkeypatch.setattr(gate_plugin, "installed_ready", lambda: True)
        home = ctx_for("")
        await ConfigCommand().handle(home)
        msg = _last_send_msg(home)
        assert "Diff preview:" in msg.text
        assert {"config:aq", "config:dp", "config:gt", "config:fu"} <= set(
            _buttons_data(msg)
        )
        ctx = ctx_for("dp")
        await ConfigCommand().handle(ctx)
        page = _last_edit_msg(ctx)
        assert "config:dp:on" in _buttons_data(page)
        assert "Ask me" in page.text

        ctx = ctx_for("dp:on")
        await ConfigCommand().handle(ctx)
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "antigravity")
        assert override is not None and override.diff_preview is True

    @pytest.mark.anyio
    async def test_diff_preview_no_config_path(self):
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="dp", text="config:dp", config_path=None)
        await cmd.handle(ctx)
        assert "Unavailable" in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_diff_preview_shown_on_home_for_claude(self, tmp_path):
        """Diff preview button should appear on home page when engine is Claude Code."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Diff preview:" in msg.text
        assert "config:dp" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_diff_preview_hidden_on_home_for_codex(self, tmp_path):
        """Diff preview button should NOT appear on home page for Codex."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="codex")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Diff preview:" not in msg.text
        assert "config:dp" not in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_diff_preview_default_label_on_home(self, tmp_path):
        """No override → home shows 'default', never 'off' (#1115)."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Diff preview: <b>default</b>  · diffs on cards" in msg.text

    @pytest.mark.anyio
    async def test_diff_preview_on_label_on_home(self, tmp_path):
        """diff_preview=True → home shows 'on'."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "claude", EngineOverrides(diff_preview=True)
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Diff preview: <b>on</b>" in msg.text

    @pytest.mark.anyio
    async def test_diff_preview_off_label_on_home(self, tmp_path):
        """diff_preview=False → home shows 'off'."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "claude", EngineOverrides(diff_preview=False)
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Diff preview: <b>off</b>" in msg.text

    @pytest.mark.anyio
    async def test_diff_preview_has_back_button(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="dp",
            text="config:dp",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        assert "config:home" in _buttons_data(_last_edit_msg(ctx))

    @pytest.mark.anyio
    async def test_diff_preview_has_clear_button(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="dp",
            text="config:dp",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        assert "config:dp:clr" in _buttons_data(_last_edit_msg(ctx))

    @pytest.mark.anyio
    async def test_diff_preview_checkmark_on(self, tmp_path):
        """When diff_preview=True, toggle button shows checkmark."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "claude", EngineOverrides(diff_preview=True)
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="dp",
            text="config:dp",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        labels = _buttons_labels(msg)
        assert "✓ On" in labels

    @pytest.mark.anyio
    async def test_diff_preview_default_label_on_page(self, tmp_path):
        """No override → page shows 'default', not 'off' (#1115)."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="dp",
            text="config:dp",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Current: <b>default</b>" in msg.text
        assert "Current: <b>off</b>" not in msg.text


# ---------------------------------------------------------------------------
# #1115: Diff preview unset is "default", not "off"
# ---------------------------------------------------------------------------

_DP_UNSET_TEXT = "approval cards show the diff; edits aren't held to preview it"


class TestDiffPreviewUnsetLabel1115:
    """Unset Diff preview still shows diffs on approval cards (Claude:
    ``run_opts.diff_preview is not False``; agy: ``card_title(diff=...)``)
    but holds no edits (both gate only on ``is True``). The page, the home
    line and the toggle tick must all say "default", never "off"."""

    @staticmethod
    async def _setup(tmp_path, monkeypatch, engine: str, value: bool | None):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        if engine == "antigravity":
            from untether.antigravity import gate_plugin

            monkeypatch.setattr(gate_plugin, "installed_ready", lambda: True)
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        pm = "ask" if engine == "antigravity" else None
        if value is not None or pm is not None:
            await prefs.set_engine_override(
                123, engine, EngineOverrides(diff_preview=value, permission_mode=pm)
            )
        return state_path

    @staticmethod
    def _ctx(state_path, engine: str, args: str = ""):
        return _make_ctx(
            args_text=args,
            text=f"config:{args}" if args else "/config",
            config_path=state_path,
            engine_ids=("codex", "claude", "antigravity"),
            default_engine=engine,
        )

    @pytest.mark.anyio
    @pytest.mark.parametrize("engine", ["claude", "antigravity"])
    async def test_page_unset_shows_default(self, tmp_path, monkeypatch, engine):
        state_path = await self._setup(tmp_path, monkeypatch, engine, None)
        ctx = self._ctx(state_path, engine, "dp")
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert f"Current: <b>default</b> — {_DP_UNSET_TEXT}" in msg.text
        # The option list no longer calls "off" the default.
        assert "buttons only (default)" not in msg.text
        assert f"• <b>default</b> (not set) — {_DP_UNSET_TEXT}" in msg.text
        labels = _buttons_labels(msg)
        assert "On" in labels
        assert "Off" in labels
        assert "Clear" in labels
        assert not any(label.startswith("✓") for label in labels)

    @pytest.mark.anyio
    @pytest.mark.parametrize("engine", ["claude", "antigravity"])
    async def test_page_on(self, tmp_path, monkeypatch, engine):
        state_path = await self._setup(tmp_path, monkeypatch, engine, True)
        ctx = self._ctx(state_path, engine, "dp")
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Current: <b>on</b>" in msg.text
        labels = _buttons_labels(msg)
        assert "✓ On" in labels
        assert "Off" in labels

    @pytest.mark.anyio
    @pytest.mark.parametrize("engine", ["claude", "antigravity"])
    async def test_page_off(self, tmp_path, monkeypatch, engine):
        state_path = await self._setup(tmp_path, monkeypatch, engine, False)
        ctx = self._ctx(state_path, engine, "dp")
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Current: <b>off</b>" in msg.text
        labels = _buttons_labels(msg)
        assert "✓ Off" in labels
        assert "On" in labels

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("engine", "value", "line"),
        [
            ("claude", None, "Diff preview: <b>default</b>  · diffs on cards"),
            # #1147: no Claude mode resolves here, so On is generic.
            (
                "claude",
                True,
                "Diff preview: <b>on</b>  · edits sent for approval wait",
            ),
            ("claude", False, "Diff preview: <b>off</b>  · buttons only"),
            ("antigravity", None, "Diff preview: <b>default</b>  · diffs on cards"),
            ("antigravity", True, "Diff preview: <b>on</b>  · edits ask first"),
            ("antigravity", False, "Diff preview: <b>off</b>  · buttons only"),
        ],
    )
    async def test_home_line(self, tmp_path, monkeypatch, engine, value, line):
        state_path = await self._setup(tmp_path, monkeypatch, engine, value)
        ctx = self._ctx(state_path, engine)
        await ConfigCommand().handle(ctx)
        assert line in _last_send_msg(ctx).text

    @pytest.mark.anyio
    @pytest.mark.parametrize("engine", ["claude", "antigravity"])
    async def test_clear_returns_home_showing_default(
        self, tmp_path, monkeypatch, engine
    ):
        state_path = await self._setup(tmp_path, monkeypatch, engine, False)
        ctx = self._ctx(state_path, engine, "dp:clr")
        await ConfigCommand().handle(ctx)
        text = _last_edit_msg(ctx).text
        assert "Diff preview: <b>default</b>  · diffs on cards" in text
        assert "Diff preview: <b>off</b>" not in text

    def test_toggle_row_without_default_ticks_nothing(self):
        from untether.telegram.commands.config import _toggle_row

        row = _toggle_row(
            "Diff",
            current=None,
            default=None,
            on_data="a",
            off_data="b",
            clr_data="c",
        )
        assert [b["text"] for b in row] == ["On", "Off", "Clear"]
        row = _toggle_row(
            "Diff",
            current=False,
            default=None,
            on_data="a",
            off_data="b",
            clr_data="c",
        )
        assert [b["text"] for b in row] == ["On", "✓ Off", "Clear"]


# ---------------------------------------------------------------------------
# #1147: Diff preview On wording follows the chat's Claude permission mode
# ---------------------------------------------------------------------------

_DP_ON_PLAIN = "• <b>on</b> — edits wait for your approval, with the diff"
_DP_ON_CLAUDE = (
    "• <b>on</b> — an edit or command that reaches Untether for approval"
    " waits for your tap, with the diff"
)
_DP_HOME_ON_PLAIN = "Diff preview: <b>on</b>  · edits ask first"
_DP_NOTE_PROMPTING_ACCEPT_EDITS = (
    "In this chat's Permission mode (<b>off</b>), Claude Code asks you"
    " itself and its cards show the diff, so On holds nothing extra:"
    " edits inside the project still run without asking."
)
# Per-mode truth (rc8 live QA, issue #1147): auto's in-project edits never
# reach Untether, and plan-auto's rubber-stamped plan lifts the gate (#283).
_DP_NOTES = {
    "plan": (
        "In this chat's Permission mode (<b>on</b>), that's an edit or command"
        " Claude tries before you approve its plan. Once you approve the plan,"
        " or one held edit, the rest of that reply runs without asking."
    ),
    "plan-auto": (
        "In this chat's Permission mode (<b>plan-auto</b>), the plan is"
        " approved for you, so only an edit or command Claude tries before its"
        " plan is held; the edits that carry out the plan run without asking."
    ),
    "auto": (
        "In this chat's Permission mode (<b>auto</b>), Claude Code approves"
        " edits inside the project itself and sends other actions to its"
        " classifier, so only what it still asks about reaches Untether:"
        " protected files, or actions after repeated classifier blocks."
    ),
    "dontAsk": (
        "In this chat's Permission mode (<b>dontAsk</b>), edits and commands"
        " are pre-approved and anything else is refused, so On rarely holds"
        " anything."
    ),
    "bypassPermissions": (
        "In this chat's Permission mode (<b>bypassPermissions</b>), Claude Code"
        " skips its permission checks, so On rarely holds anything."
    ),
}
_DP_HOME_HINTS = {
    "plan": "edits before plan approval wait",
    "plan-auto": "rarely holds: plans auto-approved",
    "auto": "only edits Claude Code asks about",
    "dontAsk": "rarely holds in this mode",
    "bypassPermissions": "rarely holds in this mode",
    "acceptEdits": "nothing extra in this mode",
    "default": "nothing extra in this mode",
    "manual": "nothing extra in this mode",
    None: "edits sent for approval wait",
}


def _dp_home_on(mode: str | None) -> str:
    return f"Diff preview: <b>on</b>  · {_DP_HOME_HINTS[mode]}"


class TestDiffPreviewOnWording1147:
    """Claude's diff gate only runs outside the prompting modes (``claude.py``
    ``not state.prompting_mode``), skips a session whose plan (or a held
    edit) was approved this reply (``_PLAN_EXIT_APPROVED``, #283/#369), and
    only ever sees what Claude Code sends to stage 6. The page and home line
    must say what On actually holds, per chat mode."""

    @staticmethod
    async def _setup(tmp_path, chat_mode: str | None):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123,
            "claude",
            EngineOverrides(diff_preview=True, permission_mode=chat_mode),
        )
        return state_path

    @staticmethod
    def _ctx(state_path, args: str = "", toml_mode: str | None = None):
        ctx = _make_ctx(
            args_text=args,
            text=f"config:{args}" if args else "/config",
            config_path=state_path,
            engine_ids=("codex", "claude"),
            default_engine="claude",
        )
        ctx.runtime.resolve_runner.return_value.runner.permission_mode = toml_mode
        return ctx

    @pytest.mark.anyio
    async def test_page_on_in_accept_edits_keeps_rc8_note(self, tmp_path):
        state_path = await self._setup(tmp_path, "acceptEdits")
        ctx = self._ctx(state_path, "dp")
        await ConfigCommand().handle(ctx)
        text = _last_edit_msg(ctx).text
        assert _DP_ON_CLAUDE in text
        assert _DP_ON_PLAIN not in text
        assert "autonomous permission modes" not in text
        assert _DP_NOTE_PROMPTING_ACCEPT_EDITS in text

    @pytest.mark.anyio
    @pytest.mark.parametrize("mode", ["default", "manual"])
    async def test_page_on_in_manual_keeps_rc8_note(self, tmp_path, mode):
        state_path = await self._setup(tmp_path, mode)
        ctx = self._ctx(state_path, "dp")
        await ConfigCommand().handle(ctx)
        text = _last_edit_msg(ctx).text
        assert _DP_ON_CLAUDE in text
        assert (
            "In this chat's Permission mode (<b>manual</b>), Claude Code asks"
            " you itself and its cards show the diff, so On holds nothing extra."
        ) in text
        assert "edits inside the project still run" not in text

    @pytest.mark.anyio
    @pytest.mark.parametrize("mode", list(_DP_NOTES))
    async def test_page_on_in_autonomous_mode_says_what_is_held(self, tmp_path, mode):
        state_path = await self._setup(tmp_path, mode)
        ctx = self._ctx(state_path, "dp")
        await ConfigCommand().handle(ctx)
        text = _last_edit_msg(ctx).text
        assert _DP_ON_CLAUDE in text
        # The rc8 plain bullet overstated auto and plan-auto (#1147 rc8 QA).
        assert _DP_ON_PLAIN not in text
        assert _DP_NOTES[mode] in text
        assert "holds nothing extra" not in text

    @pytest.mark.anyio
    async def test_page_on_in_auto_does_not_promise_in_project_edits(self, tmp_path):
        state_path = await self._setup(tmp_path, "auto")
        ctx = self._ctx(state_path, "dp")
        await ConfigCommand().handle(ctx)
        text = _last_edit_msg(ctx).text
        assert "edits wait for your approval" not in text
        assert "approves edits inside the project itself" in text

    @pytest.mark.anyio
    async def test_page_on_in_plan_auto_says_plan_edits_run(self, tmp_path):
        state_path = await self._setup(tmp_path, "plan-auto")
        ctx = self._ctx(state_path, "dp")
        await ConfigCommand().handle(ctx)
        text = _last_edit_msg(ctx).text
        assert "edits wait for your approval" not in text
        assert "the edits that carry out the plan run without asking" in text

    @pytest.mark.anyio
    async def test_page_on_with_no_mode_has_no_note(self, tmp_path):
        state_path = await self._setup(tmp_path, None)
        ctx = self._ctx(state_path, "dp")
        await ConfigCommand().handle(ctx)
        text = _last_edit_msg(ctx).text
        assert _DP_ON_CLAUDE in text
        assert "In this chat's Permission mode" not in text

    @pytest.mark.anyio
    @pytest.mark.parametrize("toml_mode", ["acceptEdits", "auto"])
    async def test_page_uses_toml_mode_when_chat_has_none(self, tmp_path, toml_mode):
        state_path = await self._setup(tmp_path, None)
        ctx = self._ctx(state_path, "dp", toml_mode=toml_mode)
        await ConfigCommand().handle(ctx)
        text = _last_edit_msg(ctx).text
        assert _DP_ON_CLAUDE in text
        if toml_mode == "auto":
            assert _DP_NOTES["auto"] in text
        else:
            assert _DP_NOTE_PROMPTING_ACCEPT_EDITS in text

    @pytest.mark.anyio
    async def test_chat_mode_wins_over_toml(self, tmp_path):
        state_path = await self._setup(tmp_path, "auto")
        ctx = self._ctx(state_path, "dp", toml_mode="acceptEdits")
        await ConfigCommand().handle(ctx)
        text = _last_edit_msg(ctx).text
        assert _DP_NOTES["auto"] in text
        assert "holds nothing extra" not in text

    @pytest.mark.anyio
    @pytest.mark.parametrize("mode", list(_DP_HOME_HINTS))
    async def test_home_line_on(self, tmp_path, mode):
        state_path = await self._setup(tmp_path, mode)
        ctx = self._ctx(state_path)
        await ConfigCommand().handle(ctx)
        text = _last_send_msg(ctx).text
        assert _dp_home_on(mode) in text
        assert "edits ask in autonomous modes" not in text
        assert _DP_HOME_ON_PLAIN not in text

    @pytest.mark.anyio
    async def test_resolve_runner_failure_falls_back_to_generic(self, tmp_path):
        state_path = await self._setup(tmp_path, None)
        ctx = self._ctx(state_path, "dp")
        ctx.runtime.resolve_runner.side_effect = RuntimeError("boom")
        await ConfigCommand().handle(ctx)
        text = _last_edit_msg(ctx).text
        assert _DP_ON_CLAUDE in text
        assert "In this chat's Permission mode" not in text

    def test_every_claude_mode_has_home_hint(self):
        from untether.runners.run_options import VALID_PERMISSION_MODES_BY_ENGINE
        from untether.telegram.commands.config import _claude_dp_on_hint

        for mode in VALID_PERMISSION_MODES_BY_ENGINE["claude"]:
            assert _claude_dp_on_hint(mode) == _DP_HOME_HINTS[mode]
        assert _claude_dp_on_hint(None) == _DP_HOME_HINTS[None]

    @pytest.mark.anyio
    async def test_antigravity_on_unchanged(self, tmp_path, monkeypatch):
        from untether.antigravity import gate_plugin
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        monkeypatch.setattr(gate_plugin, "installed_ready", lambda: True)
        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123,
            "antigravity",
            EngineOverrides(diff_preview=True, permission_mode="ask"),
        )
        ctx = _make_ctx(
            args_text="dp",
            text="config:dp",
            config_path=state_path,
            engine_ids=("codex", "claude", "antigravity"),
            default_engine="antigravity",
        )
        await ConfigCommand().handle(ctx)
        text = _last_edit_msg(ctx).text
        assert _DP_ON_PLAIN in text
        assert "reaches Untether for approval" not in text
        assert "In this chat's Permission mode" not in text


# ---------------------------------------------------------------------------
# #1167: Antigravity's Diff preview home hint follows the Permission mode
# ---------------------------------------------------------------------------

# Ask me keeps the shared hints (#1090, #1115).
_AGY_DP_ASK_HINTS = {
    True: "Diff preview: <b>on</b>  · edits ask first",
    False: "Diff preview: <b>off</b>  · buttons only",
    None: "Diff preview: <b>default</b>  · diffs on cards",
}
# Outside Ask me the gate shows no cards, so no value changes anything.
_AGY_DP_OTHER_HINTS = {
    True: "Diff preview: <b>on</b>  · only in Ask me",
    False: "Diff preview: <b>off</b>  · only in Ask me",
    None: "Diff preview: <b>default</b>  · only in Ask me",
}


class TestAgyDiffPreviewHomeHint1167:
    """agy's gate holds an edit for a card only in Ask me (``GateRun.required``);
    in Workspace, Plan first and Full access it gives no decision. The home
    line must not say "edits ask first" (or promise cards) there."""

    @staticmethod
    async def _setup(tmp_path, monkeypatch, value: bool | None, chat_mode: str | None):
        from untether.antigravity import gate_plugin
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        monkeypatch.setattr(gate_plugin, "installed_ready", lambda: True)
        state_path = tmp_path / "prefs.json"
        if value is not None or chat_mode is not None:
            prefs = ChatPrefsStore(resolve_prefs_path(state_path))
            await prefs.set_engine_override(
                123,
                "antigravity",
                EngineOverrides(diff_preview=value, permission_mode=chat_mode),
            )
        return state_path

    @staticmethod
    def _ctx(state_path, toml_mode: str | None = None):
        ctx = _make_ctx(
            args_text="",
            text="/config",
            config_path=state_path,
            engine_ids=("codex", "claude", "antigravity"),
            default_engine="antigravity",
        )
        ctx.runtime.resolve_runner.return_value.runner.default_permission_mode = (
            toml_mode
        )
        return ctx

    @pytest.mark.anyio
    @pytest.mark.parametrize("value", [True, False, None])
    @pytest.mark.parametrize("mode", ["workspace", "full", "plan", None])
    async def test_outside_ask_me_says_only_in_ask_me(
        self, tmp_path, monkeypatch, mode, value
    ):
        state_path = await self._setup(tmp_path, monkeypatch, value, mode)
        ctx = self._ctx(state_path)
        await ConfigCommand().handle(ctx)
        text = _last_send_msg(ctx).text
        assert _AGY_DP_OTHER_HINTS[value] in text
        assert "edits ask first" not in text
        assert "diffs on cards" not in text
        assert "buttons only" not in text

    @pytest.mark.anyio
    @pytest.mark.parametrize("value", [True, False, None])
    async def test_ask_me_keeps_shared_hints(self, tmp_path, monkeypatch, value):
        state_path = await self._setup(tmp_path, monkeypatch, value, "ask")
        ctx = self._ctx(state_path)
        await ConfigCommand().handle(ctx)
        text = _last_send_msg(ctx).text
        assert _AGY_DP_ASK_HINTS[value] in text
        assert "only in Ask me" not in text

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("toml_mode", "expected"),
        [("full", _AGY_DP_OTHER_HINTS[True]), ("ask", _AGY_DP_ASK_HINTS[True])],
    )
    async def test_untether_toml_mode_when_chat_has_none(
        self, tmp_path, monkeypatch, toml_mode, expected
    ):
        state_path = await self._setup(tmp_path, monkeypatch, True, None)
        ctx = self._ctx(state_path, toml_mode=toml_mode)
        await ConfigCommand().handle(ctx)
        assert expected in _last_send_msg(ctx).text

    @pytest.mark.anyio
    async def test_chat_mode_wins_over_toml(self, tmp_path, monkeypatch):
        state_path = await self._setup(tmp_path, monkeypatch, True, "workspace")
        ctx = self._ctx(state_path, toml_mode="ask")
        await ConfigCommand().handle(ctx)
        assert _AGY_DP_OTHER_HINTS[True] in _last_send_msg(ctx).text

    @pytest.mark.anyio
    async def test_unknown_stored_mode_fails_closed_to_workspace(
        self, tmp_path, monkeypatch
    ):
        state_path = await self._setup(tmp_path, monkeypatch, True, "bogus")
        ctx = self._ctx(state_path)
        await ConfigCommand().handle(ctx)
        assert _AGY_DP_OTHER_HINTS[True] in _last_send_msg(ctx).text

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("value", "chat_mode", "line"),
        [
            (True, "acceptEdits", "Diff preview: <b>on</b>  · nothing extra"),
            (True, "auto", "Diff preview: <b>on</b>  · only edits Claude Code asks"),
            (False, "auto", "Diff preview: <b>off</b>  · buttons only"),
            (None, "auto", "Diff preview: <b>default</b>  · diffs on cards"),
        ],
    )
    async def test_claude_unchanged(self, tmp_path, value, chat_mode, line):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123,
            "claude",
            EngineOverrides(diff_preview=value, permission_mode=chat_mode),
        )
        ctx = _make_ctx(
            args_text="",
            text="/config",
            config_path=state_path,
            engine_ids=("codex", "claude", "antigravity"),
            default_engine="claude",
        )
        await ConfigCommand().handle(ctx)
        text = _last_send_msg(ctx).text
        assert line in text
        assert "only in Ask me" not in text

    def test_hint_matches_page_wording(self):
        from untether.telegram.commands.config import _agy_dp_hint

        assert _agy_dp_hint("ask") is None
        for mode in ("workspace", "plan", "full", None, "bogus"):
            assert _agy_dp_hint(mode) == "only in Ask me"


# ---------------------------------------------------------------------------
# Diff preview toasts
# ---------------------------------------------------------------------------


class TestDiffPreviewToasts:
    def test_toast_diff_preview_on(self):
        assert ConfigCommand.early_answer_toast("dp:on") == "Diff preview: on"

    def test_toast_diff_preview_off(self):
        assert ConfigCommand.early_answer_toast("dp:off") == "Diff preview: off"

    def test_toast_diff_preview_clear(self):
        assert ConfigCommand.early_answer_toast("dp:clr") == "Diff preview: cleared"


class TestCostUsage:
    @pytest.mark.anyio
    async def test_cost_usage_page_renders_for_claude(self, tmp_path):
        """Claude Code sees both API cost and subscription usage toggles."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="cu",
            text="config:cu",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Cost & usage" in msg.text
        assert "API cost" in msg.text
        assert "Subscription usage" in msg.text
        buttons = _buttons_data(msg)
        # Toggle rows: cost default on -> shows off toggle; sub default off -> shows on toggle
        assert "config:cu:ac_off" in buttons
        assert "config:cu:su_on" in buttons

    @pytest.mark.anyio
    async def test_cost_usage_page_uses_footer_defaults(self, tmp_path, monkeypatch):
        """Unset per-chat toggles show the ``[footer]`` values, matching the
        home page (rc15 integration finding: the page said ``Subscription
        usage: off`` while home said ``sub on`` and finals showed ⚡)."""
        from types import SimpleNamespace

        import untether.settings as settings_mod
        from untether.settings import FooterSettings

        footer = FooterSettings(show_api_cost=False, show_subscription_usage=True)
        monkeypatch.setattr(
            settings_mod,
            "load_settings_if_exists",
            lambda *a, **k: (SimpleNamespace(footer=footer, cost_budget=None), None),
        )
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="cu",
            text="config:cu",
            config_path=tmp_path / "prefs.json",
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "<b>API cost</b>: off" in msg.text
        assert "<b>Subscription usage</b>: on" in msg.text
        buttons = _buttons_data(msg)
        assert "config:cu:ac_on" in buttons
        assert "config:cu:su_off" in buttons

    @pytest.mark.anyio
    async def test_cost_page_codex_mentions_no_5h_weekly(self, tmp_path):
        """#1412 item 4: the subscription line is engine-neutral (Codex's
        buckets aren't 5h/weekly)."""
        ctx = _make_ctx(
            args_text="cu",
            text="config:cu",
            config_path=tmp_path / "prefs.json",
            default_engine="codex",
        )
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Subscription usage" in msg.text
        assert "5h" not in msg.text and "weekly" not in msg.text
        assert "Show how much of your plan's usage limit is used." in msg.text

    @pytest.mark.anyio
    async def test_cost_usage_page_renders_for_opencode(self, tmp_path):
        """OpenCode sees API cost but not subscription usage."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="cu",
            text="config:cu",
            config_path=state_path,
            default_engine="opencode",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "API cost" in msg.text
        assert "Subscription usage" not in msg.text
        buttons = _buttons_data(msg)
        # Toggle row: cost default on -> shows off toggle; no sub row
        assert "config:cu:ac_off" in buttons
        assert "config:cu:su_on" not in buttons

    @pytest.mark.anyio
    async def test_cost_usage_guard_unsupported_engine(self, tmp_path):
        """Pi shows the guard message — no cost data available (Codex has
        subscription usage since #966)."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="cu",
            text="config:cu",
            config_path=state_path,
            default_engine="pi",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Not available" in msg.text

    @pytest.mark.anyio
    async def test_api_cost_set_on(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="cu:ac_on",
            text="config:cu:ac_on",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)

        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "claude")
        assert override is not None
        assert override.show_api_cost is True

    @pytest.mark.anyio
    async def test_api_cost_set_off(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="cu:ac_off",
            text="config:cu:ac_off",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)

        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "claude")
        assert override is not None
        assert override.show_api_cost is False

    @pytest.mark.anyio
    async def test_api_cost_clear(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "claude", EngineOverrides(show_api_cost=True)
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="cu:ac_clr",
            text="config:cu:ac_clr",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)

        override = await prefs.get_engine_override(123, "claude")
        assert override is None or override.show_api_cost is None

    @pytest.mark.anyio
    async def test_subscription_usage_set_on(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="cu:su_on",
            text="config:cu:su_on",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)

        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "claude")
        assert override is not None
        assert override.show_subscription_usage is True

    @pytest.mark.anyio
    async def test_subscription_usage_set_off(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="cu:su_off",
            text="config:cu:su_off",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)

        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "claude")
        assert override is not None
        assert override.show_subscription_usage is False

    @pytest.mark.anyio
    async def test_subscription_usage_clear(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "claude", EngineOverrides(show_subscription_usage=True)
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="cu:su_clr",
            text="config:cu:su_clr",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)

        override = await prefs.get_engine_override(123, "claude")
        assert override is None or override.show_subscription_usage is None

    @pytest.mark.anyio
    async def test_cost_usage_preserves_model(self, tmp_path):
        """Setting cost toggle should preserve model override."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(123, "claude", EngineOverrides(model="sonnet"))

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="cu:ac_off",
            text="config:cu:ac_off",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)

        override = await prefs.get_engine_override(123, "claude")
        assert override is not None
        assert override.model == "sonnet"
        assert override.show_api_cost is False

    @pytest.mark.anyio
    async def test_cost_usage_no_config_path(self):
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="cu", text="config:cu", config_path=None)
        await cmd.handle(ctx)
        assert "Unavailable" in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_cost_usage_shown_on_home_for_claude(self, tmp_path):
        """Cost & usage button should appear on home for Claude Code."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Cost & usage:" in msg.text
        assert "config:cu" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_cost_usage_shown_on_home_for_opencode(self, tmp_path):
        """Cost & usage button should appear on home for OpenCode."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="opencode")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Cost & usage:" in msg.text
        assert "config:cu" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_cost_usage_shown_on_home_for_codex(self, tmp_path):
        """#966: Codex has a subscription-usage footer, so Cost & usage shows
        with the subscription toggle only (no API cost for Codex)."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="codex")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Cost & usage:" in msg.text
        assert "config:cu" in _buttons_data(msg)
        ctx = _make_ctx(
            args_text="cu",
            text="config:cu",
            config_path=state_path,
            default_engine="codex",
        )
        await cmd.handle(ctx)
        page = _last_edit_msg(ctx)
        assert "Subscription usage" in page.text
        assert "config:cu:su_on" in _buttons_data(page)
        assert "config:cu:ac_off" not in _buttons_data(page)

    @pytest.mark.anyio
    async def test_cost_usage_hidden_on_home_for_pi(self, tmp_path):
        """Cost & usage button should NOT appear on home for Pi."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="pi")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Cost & usage:" not in msg.text
        assert "config:cu" not in _buttons_data(msg)


class TestCostUsageToasts:
    def test_toast_api_cost_on(self):
        assert ConfigCommand.early_answer_toast("cu:ac_on") == "API cost: on"

    def test_toast_api_cost_off(self):
        assert ConfigCommand.early_answer_toast("cu:ac_off") == "API cost: off"

    def test_toast_api_cost_clear(self):
        assert ConfigCommand.early_answer_toast("cu:ac_clr") == "API cost: cleared"

    def test_toast_sub_usage_on(self):
        assert ConfigCommand.early_answer_toast("cu:su_on") == "Sub usage: on"

    def test_toast_sub_usage_off(self):
        assert ConfigCommand.early_answer_toast("cu:su_off") == "Sub usage: off"

    def test_toast_sub_usage_clear(self):
        assert ConfigCommand.early_answer_toast("cu:su_clr") == "Sub usage: cleared"


# ---------------------------------------------------------------------------
# Docs links on sub-pages
# ---------------------------------------------------------------------------


class TestDocsLinks:
    """Each sub-page should include a docs link."""

    _DOCS_BASE = "littlebearapps.com/help/untether/"

    @pytest.mark.anyio
    async def test_planmode_has_docs_link(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="pm",
            text="config:pm",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        assert self._DOCS_BASE in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_verbose_has_docs_link(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="vb",
            text="config:vb",
            config_path=state_path,
        )
        await cmd.handle(ctx)
        assert self._DOCS_BASE in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_engine_has_docs_link(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="ag",
            text="config:ag",
            config_path=state_path,
        )
        await cmd.handle(ctx)
        assert self._DOCS_BASE in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_trigger_has_docs_link(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="tr",
            text="config:tr",
            config_path=state_path,
        )
        await cmd.handle(ctx)
        assert self._DOCS_BASE in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_model_has_docs_link(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="md",
            text="config:md",
            config_path=state_path,
        )
        await cmd.handle(ctx)
        assert self._DOCS_BASE in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_ask_mode_has_docs_link(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="aq",
            text="config:aq",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        assert self._DOCS_BASE in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_diff_preview_has_docs_link(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="dp",
            text="config:dp",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        assert self._DOCS_BASE in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_cost_usage_has_docs_link(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="cu",
            text="config:cu",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        assert self._DOCS_BASE in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_home_has_docs_links(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        await cmd.handle(ctx)
        text = _last_send_msg(ctx).text
        assert "Help guides" in text
        assert "Report a bug" in text
        assert "Settings guide" not in text
        assert "Troubleshooting" not in text
        # #296 D3: help-centre index + the About page's bug template.
        assert 'href="https://littlebearapps.com/help/untether/"' in text
        assert "issues/new?template=bug_report.yml" in text

    @pytest.mark.anyio
    async def test_loop_has_docs_link(self, tmp_path):
        ctx = _make_ctx(
            args_text="loop",
            text="config:loop",
            config_path=tmp_path / "prefs.json",
            default_engine="claude",
        )
        await ConfigCommand().handle(ctx)
        assert (
            "littlebearapps.com/help/untether/schedule-tasks/#loop-mode"
            in _last_edit_msg(ctx).text
        )

    @pytest.mark.anyio
    @pytest.mark.parametrize("with_manager", [True, False])
    async def test_triggers_has_docs_link(self, tmp_path, with_manager):
        from untether.triggers.manager import TriggerManager

        ctx = _make_ctx(args_text="tg", text="config:tg")
        ctx.trigger_manager = TriggerManager() if with_manager else None
        await ConfigCommand().handle(ctx)
        assert (
            "littlebearapps.com/help/untether/webhooks-and-cron/"
            in _last_edit_msg(ctx).text
        )

    @pytest.mark.anyio
    async def test_resume_line_links_tutorial(self, tmp_path):
        ctx = _make_ctx(
            args_text="rl",
            text="config:rl",
            config_path=tmp_path / "prefs.json",
            default_engine="claude",
        )
        await ConfigCommand().handle(ctx)
        assert (
            "help/untether/conversation-modes/#resume-lines-in-chat-mode"
            in _last_edit_msg(ctx).text
        )

    @pytest.mark.anyio
    async def test_codex_approval_links_interactive_approval(self, tmp_path):
        ctx = _make_ctx(
            args_text="pm", text="config:pm", config_path=tmp_path / "prefs.json"
        )
        await ConfigCommand().handle(ctx)
        assert (
            "help/untether/interactive-approval/#codex-cli--approval-policy"
            in _last_edit_msg(ctx).text
        )

    @pytest.mark.anyio
    async def test_ask_mode_links_answering_questions(self, tmp_path):
        ctx = _make_ctx(
            args_text="aq",
            text="config:aq",
            config_path=tmp_path / "prefs.json",
            default_engine="claude",
        )
        await ConfigCommand().handle(ctx)
        assert (
            "help/untether/interactive-approval/#answering-questions"
            in _last_edit_msg(ctx).text
        )

    @pytest.mark.anyio
    async def test_engine_page_has_models_link(self, tmp_path):
        ctx = _make_ctx(
            args_text="ag", text="config:ag", config_path=tmp_path / "prefs.json"
        )
        await ConfigCommand().handle(ctx)
        text = _last_edit_msg(ctx).text
        assert "help/untether/switch-engines/" in text
        assert "help/untether/model-reasoning/" in text
        assert ">Engines</a> · <a" in text


# ---------------------------------------------------------------------------
# #296: ⏰ Triggers home row
# ---------------------------------------------------------------------------


def _trigger_manager(*, crons: int = 0):
    from untether.triggers.manager import TriggerManager
    from untether.triggers.settings import parse_trigger_config

    if crons == 0:
        return TriggerManager()
    return TriggerManager(
        parse_trigger_config(
            {
                "enabled": True,
                "crons": [
                    {"id": f"c{i}", "schedule": "0 9 * * *", "prompt": "x"}
                    for i in range(crons)
                ],
            }
        )
    )


class TestHomeTriggersRow:
    @staticmethod
    async def _home(tmp_path, mgr, engine: str = "claude"):
        ctx = _make_ctx(config_path=tmp_path / "prefs.json", default_engine=engine)
        ctx.trigger_manager = mgr
        await ConfigCommand().handle(ctx)
        return _last_send_msg(ctx)

    @staticmethod
    def _last_row(msg) -> list[dict[str, str]]:
        return msg.extra["reply_markup"]["inline_keyboard"][-1]

    @pytest.mark.anyio
    async def test_no_row_without_manager(self, tmp_path):
        msg = await self._home(tmp_path, None)
        assert not any(d.startswith("config:tg") for d in _buttons_data(msg))

    @pytest.mark.anyio
    async def test_nav_and_pause_when_configured(self, tmp_path):
        row = self._last_row(await self._home(tmp_path, _trigger_manager(crons=1)))
        assert [b["callback_data"] for b in row] == ["config:tg", "config:tg:pause"]
        assert row[0]["text"].startswith("⏰ Triggers")
        assert row[1]["text"].startswith("⏸")

    @pytest.mark.anyio
    async def test_nav_and_resume_when_paused(self, tmp_path):
        mgr = _trigger_manager(crons=1)
        mgr.pause()
        row = self._last_row(await self._home(tmp_path, mgr))
        assert [b["callback_data"] for b in row] == ["config:tg", "config:tg:resume"]
        assert row[1]["text"] == "▶️ Resume triggers"

    @pytest.mark.anyio
    async def test_nav_only_when_enabled_but_empty(self, tmp_path):
        row = self._last_row(await self._home(tmp_path, _trigger_manager()))
        assert [b["callback_data"] for b in row] == ["config:tg"]

    @pytest.mark.anyio
    @pytest.mark.parametrize("engine", ["codex", "opencode"])
    async def test_row_present_for_codex_and_opencode(self, tmp_path, engine):
        msg = await self._home(tmp_path, _trigger_manager(crons=1), engine=engine)
        assert [b["callback_data"] for b in self._last_row(msg)] == [
            "config:tg",
            "config:tg:pause",
        ]

    @pytest.mark.anyio
    async def test_status_line_uses_alarm_emoji(self, tmp_path):
        text = (await self._home(tmp_path, _trigger_manager(crons=1))).text
        assert "⏰ Triggers: <b>active</b>" in text
        assert "Triggers (cron/webhook)" not in text
        assert not any("📡" in line and "Trigger" in line for line in text.splitlines())

    @pytest.mark.anyio
    async def test_listen_keeps_satellite_emoji(self, tmp_path):
        msg = await self._home(tmp_path, _trigger_manager(crons=1))
        labels = {
            b["text"]: b["callback_data"]
            for row in msg.extra["reply_markup"]["inline_keyboard"]
            for b in row
        }
        assert labels["📡 Listen"] == "config:tr"
        assert not any("📡" in label and "Trigger" in label for label in labels)


# ---------------------------------------------------------------------------
# Home page grouped sections
# ---------------------------------------------------------------------------


class TestHomePageSections:
    @pytest.mark.anyio
    async def test_claude_home_has_agent_controls_section(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        await cmd.handle(ctx)
        text = _last_send_msg(ctx).text
        assert "Agent controls" in text
        assert "Claude Code" in text

    @pytest.mark.anyio
    async def test_non_permission_engine_home_no_agent_controls(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="opencode")
        await cmd.handle(ctx)
        text = _last_send_msg(ctx).text
        assert "Agent controls" not in text

    @pytest.mark.anyio
    async def test_home_has_display_section(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        await cmd.handle(ctx)
        assert "Display" in _last_send_msg(ctx).text

    @pytest.mark.anyio
    async def test_home_has_routing_section(self, tmp_path):
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        await cmd.handle(ctx)
        assert "Routing" in _last_send_msg(ctx).text

    @pytest.mark.anyio
    async def test_home_micro_hint_verbose_off(self, tmp_path):
        """Verbose=off should show 'compact progress' hint."""
        state_path = tmp_path / "prefs.json"
        _VERBOSE_OVERRIDES[123] = "compact"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        await cmd.handle(ctx)
        assert "compact progress" in _last_send_msg(ctx).text

    @pytest.mark.anyio
    async def test_home_micro_hint_trigger_all(self, tmp_path):
        """Trigger=all should show 'respond to everything' hint."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        await cmd.handle(ctx)
        assert "respond to everything" in _last_send_msg(ctx).text

    @pytest.mark.anyio
    async def test_home_no_versions_line(self, tmp_path, monkeypatch):
        """Versions line moved to About page — should not appear on home."""
        from untether.telegram import backend as telegram_backend

        monkeypatch.setattr(
            telegram_backend, "_detect_cli_version", lambda cmd: "1.0.0"
        )
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        await cmd.handle(ctx)
        text = _last_send_msg(ctx).text
        assert "py " not in text
        assert "claude 1.0.0" not in text

    @pytest.mark.anyio
    async def test_home_has_about_button(self, tmp_path):
        """Home page should have an About button."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        await cmd.handle(ctx)
        assert "config:ab" in _buttons_data(_last_send_msg(ctx))

    @pytest.mark.anyio
    async def test_home_has_about_button_codex(self, tmp_path):
        """About button appears for non-Claude engines too."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="codex")
        await cmd.handle(ctx)
        assert "config:ab" in _buttons_data(_last_send_msg(ctx))

    @pytest.mark.anyio
    async def test_home_has_about_button_gemini(self, tmp_path):
        """About button appears for Gemini engine."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="gemini")
        await cmd.handle(ctx)
        assert "config:ab" in _buttons_data(_last_send_msg(ctx))


# ---------------------------------------------------------------------------
# About page
# ---------------------------------------------------------------------------


class TestAboutPage:
    @pytest.mark.anyio
    async def test_about_shows_version(self, tmp_path):
        """About page should show Untether version."""
        from untether import __version__

        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="ab", text="config:ab", config_path=state_path)
        await cmd.handle(ctx)
        text = _last_edit_msg(ctx).text
        assert __version__ in text
        assert "About Untether" in text

    @pytest.mark.anyio
    async def test_about_shows_versions_line(self, tmp_path, monkeypatch):
        """About page should show engine versions."""
        from untether.telegram import backend as telegram_backend

        monkeypatch.setattr(
            telegram_backend, "_detect_cli_version", lambda cmd: "1.0.0"
        )
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="ab", text="config:ab", config_path=state_path)
        await cmd.handle(ctx)
        text = _last_edit_msg(ctx).text
        assert "py " in text
        assert "claude 1.0.0" in text

    @pytest.mark.anyio
    async def test_about_shows_github_links(self, tmp_path):
        """About page should show GitHub repo and issue links."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="ab", text="config:ab", config_path=state_path)
        await cmd.handle(ctx)
        text = _last_edit_msg(ctx).text
        assert "github.com/littlebearapps/untether" in text
        assert "Report a bug" in text
        assert "Feature request" in text

    @pytest.mark.anyio
    async def test_about_has_back_button(self, tmp_path):
        """About page should have a back button."""
        state_path = tmp_path / "prefs.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="ab", text="config:ab", config_path=state_path)
        await cmd.handle(ctx)
        assert "config:home" in _buttons_data(_last_edit_msg(ctx))


# ---------------------------------------------------------------------------
# Resume line toggle (#128)
# ---------------------------------------------------------------------------


class TestResumeLine:
    @pytest.mark.anyio
    async def test_resume_line_page_renders(self, tmp_path):
        state_path = tmp_path / "state.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rl",
            text="config:rl",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Resume line" in msg.text
        data = _buttons_data(msg)
        # Toggle row: shows on or off toggle (depending on config default) and clear
        assert "config:rl:on" in data or "config:rl:off" in data
        assert "config:rl:clr" in data

    @pytest.mark.anyio
    async def test_resume_line_set_on(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "state.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rl:on",
            text="config:rl:on",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "settings" in msg.text.lower()

        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "claude")
        assert override is not None
        assert override.show_resume_line is True

    @pytest.mark.anyio
    async def test_resume_line_set_off(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "state.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rl:off",
            text="config:rl:off",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)

        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "claude")
        assert override is not None
        assert override.show_resume_line is False

    @pytest.mark.anyio
    async def test_resume_line_clear(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "state.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "claude", EngineOverrides(show_resume_line=True)
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="rl:clr",
            text="config:rl:clr",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)

        override = await prefs.get_engine_override(123, "claude")
        assert override is None or override.show_resume_line is None

    @pytest.mark.anyio
    async def test_resume_line_shown_on_home(self, tmp_path):
        state_path = tmp_path / "state.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(config_path=state_path, default_engine="claude")
        await cmd.handle(ctx)
        msg = _last_send_msg(ctx)
        assert "Resume line:" in msg.text
        assert "config:rl" in _buttons_data(msg)

    @pytest.mark.anyio
    async def test_resume_line_no_config_path(self):
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="rl", text="config:rl", config_path=None)
        await cmd.handle(ctx)
        assert "Unavailable" in _last_edit_msg(ctx).text


class TestInfoLine243:
    """#243: the 🏷 Info line page and home row, on every engine."""

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "engine", ["claude", "codex", "opencode", "pi", "antigravity", "gemini"]
    )
    async def test_home_row_and_page(self, tmp_path, engine):
        path = tmp_path / "state.json"
        ctx = _make_ctx(config_path=path, default_engine=engine)
        await ConfigCommand().handle(ctx)
        home = _last_send_msg(ctx)
        assert "Info line: <b>on</b>" in home.text
        assert "config:il" in _buttons_data(home)

        ctx = _make_ctx(
            args_text="il", text="config:il", config_path=path, default_engine=engine
        )
        await ConfigCommand().handle(ctx)
        page = _last_edit_msg(ctx)
        assert "a reply can't read the project or branch from an old" in page.text
        # #1768: the choice is saved per engine; the page has to say so.
        assert f"on <b>{engine}</b> only" in page.text
        assert "[footer] show_info_line" in page.text
        assert "✓ On" in _buttons_labels(page)

    @pytest.mark.anyio
    async def test_toggle_keeps_other_overrides_and_clears(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        path = tmp_path / "state.json"
        prefs = ChatPrefsStore(resolve_prefs_path(path))
        await prefs.set_engine_override(
            123, "claude", EngineOverrides(loop_enabled=True)
        )
        for action, stored, label in (
            ("off", False, "off"),
            ("on", True, "on"),
            ("clr", None, "on"),
        ):
            ctx = _make_ctx(
                args_text=f"il:{action}",
                text=f"config:il:{action}",
                config_path=path,
                default_engine="claude",
            )
            await ConfigCommand().handle(ctx)
            override = await prefs.get_engine_override(123, "claude")
            assert override == EngineOverrides(loop_enabled=True, show_info_line=stored)
            assert f"Info line: <b>{label}</b>" in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_unset_follows_the_footer_setting(self, tmp_path):
        from unittest.mock import patch

        from untether.settings import FooterSettings

        settings = MagicMock(footer=FooterSettings(show_info_line=False))
        ctx = _make_ctx(
            args_text="il", text="config:il", config_path=tmp_path / "state.json"
        )
        with patch(
            "untether.settings.load_settings_if_exists",
            return_value=(settings, tmp_path / "untether.toml"),
        ):
            await ConfigCommand().handle(ctx)
        assert "Current: <b>off</b>" in _last_edit_msg(ctx).text

    @pytest.mark.anyio
    async def test_no_config_path(self):
        ctx = _make_ctx(args_text="il", text="config:il", config_path=None)
        await ConfigCommand().handle(ctx)
        assert "Unavailable" in _last_edit_msg(ctx).text

    def test_toasts(self):
        toast = ConfigCommand.early_answer_toast
        assert toast("il:off") == "Info line: off"
        assert toast("il:clr") == "Info line: cleared"
        assert toast("il") is None


# ---------------------------------------------------------------------------
# Resume line toasts
# ---------------------------------------------------------------------------


class TestResumeLineToasts:
    def test_toast_rl_on(self):
        assert ConfigCommand.early_answer_toast("rl:on") == "Resume line: on"

    def test_toast_rl_off(self):
        assert ConfigCommand.early_answer_toast("rl:off") == "Resume line: off"

    def test_toast_rl_clr(self):
        assert ConfigCommand.early_answer_toast("rl:clr") == "Resume line: cleared"

    def test_toast_rl_nav(self):
        assert ConfigCommand.early_answer_toast("rl") is None


# ---------------------------------------------------------------------------
# Budget settings (#129)
# ---------------------------------------------------------------------------


class TestBudgetSettings:
    @pytest.mark.anyio
    async def test_budget_section_renders_on_cost_page(self, tmp_path):
        """Navigate to cu page with claude engine, verify budget toggle rows."""
        state_path = tmp_path / "state.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="cu",
            text="config:cu",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Budget" in msg.text
        data = _buttons_data(msg)
        # Toggle rows show one toggle + clear per row
        assert "config:cu:bg_clr" in data
        assert "config:cu:bc_clr" in data
        # At least one of on/off per toggle
        assert "config:cu:bg_on" in data or "config:cu:bg_off" in data
        assert "config:cu:bc_on" in data or "config:cu:bc_off" in data

    @pytest.mark.anyio
    async def test_budget_toggle_on(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "state.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="cu:bg_on",
            text="config:cu:bg_on",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Cost & usage" in msg.text

        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "claude")
        assert override is not None
        assert override.budget_enabled is True

    @pytest.mark.anyio
    async def test_budget_toggle_off(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "state.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="cu:bg_off",
            text="config:cu:bg_off",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)

        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "claude")
        assert override is not None
        assert override.budget_enabled is False

    @pytest.mark.anyio
    async def test_budget_clear(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "state.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "claude", EngineOverrides(budget_enabled=True)
        )

        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="cu:bg_clr",
            text="config:cu:bg_clr",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)

        override = await prefs.get_engine_override(123, "claude")
        assert override is None or override.budget_enabled is None

    @pytest.mark.anyio
    async def test_auto_cancel_toggle_on(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "state.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="cu:bc_on",
            text="config:cu:bc_on",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)

        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "claude")
        assert override is not None
        assert override.budget_auto_cancel is True

    @pytest.mark.anyio
    async def test_auto_cancel_toggle_off(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "state.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="cu:bc_off",
            text="config:cu:bc_off",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)

        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "claude")
        assert override is not None
        assert override.budget_auto_cancel is False

    @pytest.mark.anyio
    async def test_896_stop_at_limit_label_and_round_trip(self, tmp_path):
        """#896: the toggle is labelled honestly and its state round-trips:
        on → stored True and shown on, clear → stored None, back to default."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "state.json"
        cmd = ConfigCommand()
        ctx = _make_ctx(
            args_text="cu:bc_on",
            text="config:cu:bc_on",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Auto-cancel" not in msg.text
        assert "Stop at limit: on" in msg.text
        assert (
            "Stops new runs once the daily budget is reached and ends a session "
            "after the reply that passes the per-run budget. It can't interrupt "
            "a reply in progress."
        ) in msg.text
        keyboard = msg.extra["reply_markup"]["inline_keyboard"]
        labels = [b["text"] for row in keyboard for b in row]
        assert any("Stop at limit: on" in t for t in labels)
        assert not any("Auto-cancel" in t for t in labels)
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "claude")
        assert override is not None and override.budget_auto_cancel is True

        ctx = _make_ctx(
            args_text="cu:bc_clr",
            text="config:cu:bc_clr",
            config_path=state_path,
            default_engine="claude",
        )
        await cmd.handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "Stop at limit: off" in msg.text
        override = await prefs.get_engine_override(123, "claude")
        assert override is None or override.budget_auto_cancel is None


# ---------------------------------------------------------------------------
# Budget toasts
# ---------------------------------------------------------------------------


class TestBudgetToasts:
    def test_toast_bg_on(self):
        assert ConfigCommand.early_answer_toast("cu:bg_on") == "Budget: on"

    def test_toast_bg_off(self):
        assert ConfigCommand.early_answer_toast("cu:bg_off") == "Budget: off"

    def test_toast_bg_clr(self):
        assert ConfigCommand.early_answer_toast("cu:bg_clr") == "Budget: cleared"

    def test_toast_bc_on(self):
        assert ConfigCommand.early_answer_toast("cu:bc_on") == "Stop at limit: on"

    def test_toast_bc_off(self):
        assert ConfigCommand.early_answer_toast("cu:bc_off") == "Stop at limit: off"

    def test_toast_bc_clr(self):
        assert ConfigCommand.early_answer_toast("cu:bc_clr") == "Stop at limit: cleared"


# ── #294: /config triggers (tg) page ────────────────────────────────────


class TestTriggersPage:
    @pytest.mark.anyio
    async def test_title_uses_alarm_clock(self, tmp_path):
        ctx = _make_ctx(args_text="tg", text="config:tg")
        ctx.trigger_manager = _trigger_manager(crons=1)
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert msg.text.startswith("<b>⏰ Triggers")
        assert not any(
            "📡" in label and "Trigger" in label for label in _buttons_labels(msg)
        )

    @pytest.mark.anyio
    async def test_no_trigger_manager_shows_unavailable(self, tmp_path):
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="tg", text="config:tg")
        ctx.trigger_manager = None
        await cmd.handle(ctx)
        text = _last_edit_msg(ctx).text
        assert "Triggers" in text
        assert "Unavailable" in text

    @pytest.mark.anyio
    async def test_no_triggers_configured_shows_empty_message(self, tmp_path):
        from untether.triggers.manager import TriggerManager

        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="tg", text="config:tg")
        ctx.trigger_manager = TriggerManager()
        await cmd.handle(ctx)
        text = _last_edit_msg(ctx).text
        assert "Triggers" in text
        assert "No crons or webhooks configured" in text

    @pytest.mark.anyio
    async def test_pause_action_pauses_manager(self, tmp_path):
        from untether.triggers.manager import TriggerManager
        from untether.triggers.settings import parse_trigger_config

        mgr = TriggerManager(
            parse_trigger_config(
                {
                    "enabled": True,
                    "crons": [
                        {"id": "a", "schedule": "0 9 * * *", "prompt": "x"},
                    ],
                }
            )
        )
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="tg:pause", text="config:tg:pause")
        ctx.trigger_manager = mgr
        await cmd.handle(ctx)
        assert mgr.is_paused is True
        text = _last_edit_msg(ctx).text
        # Status reflects the new paused state.
        assert "paused" in text

    @pytest.mark.anyio
    async def test_resume_action_resumes_manager(self, tmp_path):
        from untether.triggers.manager import TriggerManager
        from untether.triggers.settings import parse_trigger_config

        mgr = TriggerManager(
            parse_trigger_config(
                {
                    "enabled": True,
                    "crons": [
                        {"id": "a", "schedule": "0 9 * * *", "prompt": "x"},
                    ],
                }
            )
        )
        mgr.pause()
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="tg:resume", text="config:tg:resume")
        ctx.trigger_manager = mgr
        await cmd.handle(ctx)
        assert mgr.is_paused is False

    def test_toast_pause_resume(self):
        assert ConfigCommand.early_answer_toast("tg:pause") == "⏸ Triggers paused"
        assert ConfigCommand.early_answer_toast("tg:resume") == "▶️ Triggers resumed"


# ── #271 Tier 2 + Tier 3: per-chat trigger list + last-fired ──────────────


class TestTriggersPagePerChat:
    @pytest.fixture(autouse=True)
    def _reset_history(self):
        from untether.triggers import history

        history.reset_history()
        yield
        history.reset_history()

    @pytest.mark.anyio
    async def test_lists_crons_for_current_chat(self, tmp_path):
        from untether.triggers.manager import TriggerManager
        from untether.triggers.settings import parse_trigger_config

        cfg = parse_trigger_config(
            {
                "enabled": True,
                "crons": [
                    {
                        "id": "morning",
                        "schedule": "0 9 * * *",
                        "prompt": "good morning",
                        "chat_id": 123,
                        "project": "lba-1",
                        "engine": "claude",
                    },
                ],
            }
        )
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="tg", text="config:tg", chat_id=123)
        ctx.trigger_manager = TriggerManager(cfg)
        await cmd.handle(ctx)
        text = _last_edit_msg(ctx).text
        assert "<b>Crons</b>" in text
        assert "morning" in text
        # describe_cron output for "0 9 * * *"
        assert "9:00" in text
        assert "lba-1" in text
        assert "claude" in text
        assert "last <i>never</i>" in text

    @pytest.mark.anyio
    async def test_743_triggers_page_shows_cron_model_and_effort(self, tmp_path):
        from untether.triggers.manager import TriggerManager
        from untether.triggers.settings import parse_trigger_config

        base = {"schedule": "0 9 * * *", "prompt": "hi", "chat_id": 123}
        cfg = parse_trigger_config(
            {
                "enabled": True,
                "crons": [
                    {"id": "cheap", **base, "model": "sonnet", "reasoning": "low"},
                    {"id": "plain", **base},
                    {"id": "odd", **base, "model": "<b>x</b>"},
                ],
            }
        )
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="tg", text="config:tg", chat_id=123)
        ctx.trigger_manager = TriggerManager(cfg)
        await cmd.handle(ctx)
        text = _last_edit_msg(ctx).text
        rows = {line.split("</code>")[0]: line for line in text.splitlines()}
        cheap = rows["<code>cheap"]
        assert "model=<i>sonnet</i>" in cheap
        assert "effort=<i>low</i>" in cheap
        plain = rows["<code>plain"]
        assert "model=" not in plain and "effort=" not in plain
        assert "model=<i>&lt;b&gt;x&lt;/b&gt;</i>" in rows["<code>odd"]

    @pytest.mark.anyio
    async def test_lists_webhooks_for_current_chat(self, tmp_path):
        from untether.triggers.manager import TriggerManager
        from untether.triggers.settings import parse_trigger_config

        cfg = parse_trigger_config(
            {
                "enabled": True,
                "webhooks": [
                    {
                        "id": "gh-push",
                        "path": "/webhooks/github",
                        "auth": "hmac-sha256",
                        "secret": "s" * 32,
                        "prompt_template": "push from ${repository}",
                        "chat_id": 123,
                        "project": "untether",
                    },
                ],
            }
        )
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="tg", text="config:tg", chat_id=123)
        ctx.trigger_manager = TriggerManager(cfg)
        await cmd.handle(ctx)
        text = _last_edit_msg(ctx).text
        assert "<b>Webhooks</b>" in text
        assert "gh-push" in text
        assert "/webhooks/github" in text
        assert "auth=<i>hmac-sha256</i>" in text
        assert "untether" in text
        assert "model=" not in text and "mode=" not in text

    @pytest.mark.anyio
    async def test_1122_webhook_row_shows_run_options(self, tmp_path):
        from untether.triggers.manager import TriggerManager
        from untether.triggers.settings import parse_trigger_config

        cfg = parse_trigger_config(
            {
                "enabled": True,
                "webhooks": [
                    {
                        "id": "qa",
                        "path": "/hooks/qa",
                        "auth": "none",
                        "prompt_template": "x",
                        "chat_id": 123,
                        "engine": "claude",
                        "permission_mode": "auto",
                        "model": "sonnet",
                        "reasoning": "low",
                    },
                ],
            }
        )
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="tg", text="config:tg", chat_id=123)
        ctx.trigger_manager = TriggerManager(cfg)
        await cmd.handle(ctx)
        text = _last_edit_msg(ctx).text
        (row,) = [line for line in text.splitlines() if line.startswith("<code>qa")]
        assert "model=<i>sonnet</i> · effort=<i>low</i> · mode=<i>auto</i>" in row
        assert "turns=" not in row and "limit=" not in row and "quiet" not in row

    @pytest.mark.anyio
    async def test_trigger_row_shows_run_budgets(self, tmp_path):
        """#1412 item 13: #1125's budgets and #1220's quiet end show on the
        row, only when set."""
        from untether.triggers.manager import TriggerManager
        from untether.triggers.settings import parse_trigger_config

        cfg = parse_trigger_config(
            {
                "enabled": True,
                "crons": [
                    {
                        "id": "nightly",
                        "schedule": "0 3 * * *",
                        "prompt": "x",
                        "chat_id": 123,
                        "engine": "claude",
                        "max_turns": 5,
                        "max_budget_usd": 0.5,
                        "max_elapsed_s": 600,
                        "quiet_unless_output": True,
                    },
                ],
            }
        )
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="tg", text="config:tg", chat_id=123)
        ctx.trigger_manager = TriggerManager(cfg)
        await cmd.handle(ctx)
        text = _last_edit_msg(ctx).text
        (row,) = [line for line in text.splitlines() if "nightly" in line]
        assert (
            "turns=<i>5</i> · budget=<i>$0.50</i> · limit=<i>600s</i> · <i>quiet</i>"
            in row
        )
        assert "runs=" not in row

    @pytest.mark.anyio
    async def test_trigger_row_shows_runs_today_and_quiet_hours(self, tmp_path):
        """#1568: a cron in its own zone, a webhook in default_timezone."""
        from datetime import UTC, datetime
        from zoneinfo import ZoneInfo

        from untether.triggers import caps
        from untether.triggers.manager import TriggerManager
        from untether.triggers.settings import parse_trigger_config

        limits = {"max_runs_per_day": 10, "quiet_hours": "21:00-07:00"}
        cfg = parse_trigger_config(
            {
                "enabled": True,
                "default_timezone": "Pacific/Kiritimati",
                "crons": [
                    {
                        "id": "nightly",
                        "schedule": "0 3 * * *",
                        "prompt": "x",
                        "chat_id": 123,
                        "timezone": "Pacific/Pago_Pago",
                        "max_runs_per_day": 10,
                    }
                ],
                "webhooks": [
                    {
                        "id": "hook",
                        "path": "/h",
                        "auth": "none",
                        "prompt_template": "x",
                        "chat_id": 123,
                        **limits,
                    }
                ],
            }
        )
        # The two zones are 25 hours apart, so never on the same date.
        now = datetime.now(UTC)
        caps.reset_caps()
        try:
            for trigger, zone in (
                (cfg.crons[0], "Pacific/Pago_Pago"),
                (cfg.webhooks[0], "Pacific/Kiritimati"),
            ):
                day = now.astimezone(ZoneInfo(zone)).replace(hour=12)
                for _ in range(3):
                    caps.gate(trigger, day)
            ctx = _make_ctx(args_text="tg", text="config:tg", chat_id=123)
            ctx.trigger_manager = TriggerManager(cfg)
            await ConfigCommand().handle(ctx)
        finally:
            caps.reset_caps()
        lines = _last_edit_msg(ctx).text.splitlines()
        (cron,) = [line for line in lines if "nightly" in line]
        (hook,) = [line for line in lines if ">hook<" in line]
        assert "runs=<i>3/10</i> · last" in cron
        assert "runs=<i>3/10</i> · quiet <i>21:00–07:00</i> · last" in hook

    @pytest.mark.anyio
    async def test_filters_to_current_chat(self, tmp_path):
        from untether.triggers.manager import TriggerManager
        from untether.triggers.settings import parse_trigger_config

        cfg = parse_trigger_config(
            {
                "enabled": True,
                "crons": [
                    {
                        "id": "mine",
                        "schedule": "0 9 * * *",
                        "prompt": "x",
                        "chat_id": 123,
                    },
                    {
                        "id": "other-chat",
                        "schedule": "0 9 * * *",
                        "prompt": "x",
                        "chat_id": 999,
                    },
                ],
            }
        )
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="tg", text="config:tg", chat_id=123)
        ctx.trigger_manager = TriggerManager(cfg)
        await cmd.handle(ctx)
        text = _last_edit_msg(ctx).text
        assert "mine" in text
        assert "other-chat" not in text

    @pytest.mark.anyio
    async def test_default_chat_id_fallback(self, tmp_path):
        from untether.triggers.manager import TriggerManager
        from untether.triggers.settings import parse_trigger_config

        # Cron has no chat_id; should resolve via default_chat_id.
        cfg = parse_trigger_config(
            {
                "enabled": True,
                "crons": [
                    {
                        "id": "global",
                        "schedule": "0 9 * * *",
                        "prompt": "x",
                    },
                ],
            }
        )
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="tg", text="config:tg", chat_id=123)
        ctx.trigger_manager = TriggerManager(cfg)
        ctx.default_chat_id = 123
        await cmd.handle(ctx)
        text = _last_edit_msg(ctx).text
        assert "global" in text

    @pytest.mark.anyio
    async def test_omits_subsection_when_no_chat_triggers(self, tmp_path):
        from untether.triggers.manager import TriggerManager
        from untether.triggers.settings import parse_trigger_config

        # All triggers belong to a different chat.
        cfg = parse_trigger_config(
            {
                "enabled": True,
                "crons": [
                    {
                        "id": "elsewhere",
                        "schedule": "0 9 * * *",
                        "prompt": "x",
                        "chat_id": 999,
                    },
                ],
            }
        )
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="tg", text="config:tg", chat_id=123)
        ctx.trigger_manager = TriggerManager(cfg)
        await cmd.handle(ctx)
        text = _last_edit_msg(ctx).text
        # Status line still shows total count, but the per-chat lists are absent.
        assert "1" in text  # cron count in status
        assert "<b>Crons</b>" not in text
        assert "<b>Webhooks</b>" not in text

    @pytest.mark.anyio
    async def test_renders_last_fired_when_history_present(self, tmp_path):
        from untether.triggers import history
        from untether.triggers.manager import TriggerManager
        from untether.triggers.settings import parse_trigger_config

        history.init_history(tmp_path / "untether.toml")
        history.record_fired("cron", "morning")

        cfg = parse_trigger_config(
            {
                "enabled": True,
                "crons": [
                    {
                        "id": "morning",
                        "schedule": "0 9 * * *",
                        "prompt": "x",
                        "chat_id": 123,
                    },
                ],
            }
        )
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="tg", text="config:tg", chat_id=123)
        ctx.trigger_manager = TriggerManager(cfg)
        await cmd.handle(ctx)
        text = _last_edit_msg(ctx).text
        # Should show "just now" since we just recorded.
        assert "last <i>just now</i>" in text

    @pytest.mark.anyio
    async def test_cron_list_caps_at_ten_with_overflow_marker(self, tmp_path):
        from untether.triggers.manager import TriggerManager
        from untether.triggers.settings import parse_trigger_config

        cfg = parse_trigger_config(
            {
                "enabled": True,
                "crons": [
                    {
                        "id": f"c{i:02d}",
                        "schedule": "0 9 * * *",
                        "prompt": "x",
                        "chat_id": 123,
                    }
                    for i in range(13)
                ],
            }
        )
        cmd = ConfigCommand()
        ctx = _make_ctx(args_text="tg", text="config:tg", chat_id=123)
        ctx.trigger_manager = TriggerManager(cfg)
        await cmd.handle(ctx)
        text = _last_edit_msg(ctx).text
        # First 10 listed; remaining 3 collapsed into the overflow marker.
        assert "c00" in text
        assert "c09" in text
        assert "c10" not in text
        assert "…and 3 more" in text


# ---------------------------------------------------------------------------
# #903: every setter preserves the fields it doesn't change (loop_enabled)
# ---------------------------------------------------------------------------

_903_CLAUDE_ACTIONS = [
    "pm:on",
    "pm:off",
    "pm:pa",
    "pm:auto",
    "pm:clr",
    "rs:hi",
    "rs:clr",
    "md:clr",
    "ag:md_clr",
    "aq:on",
    "aq:off",
    "aq:clr",
    "dp:on",
    "dp:off",
    "dp:clr",
    "cu:ac_on",
    "cu:ac_off",
    "cu:ac_clr",
    "cu:su_on",
    "cu:su_clr",
    "cu:bg_on",
    "cu:bg_clr",
    "cu:bc_on",
    "cu:bc_clr",
    "rl:on",
    "rl:off",
    "rl:clr",
]


@pytest.mark.anyio
@pytest.mark.parametrize("args", _903_CLAUDE_ACTIONS)
async def test_903_setter_keeps_loop_override(tmp_path, args):
    """#903: changing any other setting must not clear Loop mode."""
    from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

    state_path = tmp_path / "prefs.json"
    cmd = ConfigCommand()
    await cmd.handle(
        _make_ctx(
            args_text="loop:on",
            text="config:loop:on",
            config_path=state_path,
            default_engine="claude",
        )
    )
    await cmd.handle(
        _make_ctx(
            args_text=args,
            text=f"config:{args}",
            config_path=state_path,
            default_engine="claude",
        )
    )
    prefs = ChatPrefsStore(resolve_prefs_path(state_path))
    override = await prefs.get_engine_override(123, "claude")
    assert override is not None
    assert override.loop_enabled is True


@pytest.mark.anyio
@pytest.mark.parametrize("args", ["pm:fa", "pm:safe", "pm:clr", "rs:hi", "cu:ac_on"])
async def test_903_codex_setter_keeps_other_fields(tmp_path, args):
    """#903: a Codex setter keeps a previously set field (show_resume_line)."""
    from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

    state_path = tmp_path / "prefs.json"
    cmd = ConfigCommand()
    for step in ("rl:off", args):
        await cmd.handle(
            _make_ctx(
                args_text=step,
                text=f"config:{step}",
                config_path=state_path,
                default_engine="codex",
            )
        )
    prefs = ChatPrefsStore(resolve_prefs_path(state_path))
    override = await prefs.get_engine_override(123, "codex")
    assert override is not None
    assert override.show_resume_line is False


def test_903_no_field_by_field_override_rebuilds():
    """#903: setters must copy the current override, never rebuild it field
    by field (a forgotten field is silently cleared)."""
    import re

    src = Path(__file__).resolve().parents[1] / "src" / "untether"
    offenders = [
        str(path.relative_to(src))
        for path in src.rglob("*.py")
        if path.name != "engine_overrides.py"
        and re.search(r"\bEngineOverrides\(\s*\n\s*\w+=", path.read_text())
    ]
    assert offenders == []


class TestStaleButtons1281:
    """#1281: stale /config buttons never change another engine's setting,
    and the toast says what actually happened."""

    @pytest.mark.anyio
    async def test_stale_claude_clear_keeps_codex_safe(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.commands.config import _LATE_TOASTS, _STALE_TOAST
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "codex", EngineOverrides(permission_mode="safe")
        )
        ctx = _make_ctx(
            args_text="pm:clr",
            text="config:pm:clr",
            config_path=state_path,
            default_engine="codex",
            callback_query_id="cb-stale",
        )
        await ConfigCommand().handle(ctx)
        override = await prefs.get_engine_override(123, "codex")
        assert override is not None and override.permission_mode == "safe"
        assert ConfigCommand.pop_late_toast("cb-stale") == _STALE_TOAST
        # #1473: the stale page is left alone, not redrawn for Codex.
        ctx.executor.edit.assert_not_called()
        assert _LATE_TOASTS == {}

    @pytest.mark.anyio
    async def test_stale_codex_page_never_turns_into_claude_page_1473(self, tmp_path):
        """#1473: Safe then Clear override on an old Codex page, chat now on
        Claude in plan mode: both taps are stale and Claude keeps plan."""
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.commands.config import _STALE_TOAST
        from untether.telegram.engine_overrides import EngineOverrides

        state_path = tmp_path / "prefs.json"
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        await prefs.set_engine_override(
            123, "claude", EngineOverrides(permission_mode="plan")
        )
        for n, action in enumerate(("safe", "cxc")):
            ctx = _make_ctx(
                args_text=f"pm:{action}",
                text=f"config:pm:{action}",
                config_path=state_path,
                default_engine="claude",
                callback_query_id=f"cb-{n}",
            )
            await ConfigCommand().handle(ctx)
            assert ConfigCommand.pop_late_toast(f"cb-{n}") == _STALE_TOAST
            # Pre-fix the Safe tap redrew the message as Claude's page, whose
            # Clear override (`pm:clr`) then cleared Claude's plan mode.
            ctx.executor.edit.assert_not_called()
        override = await prefs.get_engine_override(123, "claude")
        assert override is not None and override.permission_mode == "plan"

    @pytest.mark.anyio
    async def test_stale_codex_safe_on_claude_stores_nothing(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.commands.config import _STALE_TOAST

        state_path = tmp_path / "prefs.json"
        ctx = _make_ctx(
            args_text="pm:safe",
            text="config:pm:safe",
            config_path=state_path,
            default_engine="claude",
            callback_query_id="cb-1",
        )
        await ConfigCommand().handle(ctx)
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        assert await prefs.get_engine_override(123, "claude") is None
        assert await prefs.get_engine_override(123, "codex") is None
        assert ConfigCommand.pop_late_toast("cb-1") == _STALE_TOAST

    @pytest.mark.anyio
    async def test_valid_tap_toasts_the_change(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path

        state_path = tmp_path / "prefs.json"
        ctx = _make_ctx(
            args_text="pm:safe",
            text="config:pm:safe",
            config_path=state_path,
            default_engine="codex",
            callback_query_id="cb-2",
        )
        await ConfigCommand().handle(ctx)
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        override = await prefs.get_engine_override(123, "codex")
        assert override is not None and override.permission_mode == "safe"
        assert ConfigCommand.pop_late_toast("cb-2") == "Approval policy: safe"

    @pytest.mark.anyio
    async def test_unavailable_engine_and_empty_triggers(self, tmp_path):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.commands.config import _STALE_TOAST

        state_path = tmp_path / "prefs.json"
        ctx = _make_ctx(
            args_text="ag:pi",
            text="config:ag:pi",
            config_path=state_path,
            callback_query_id="cb-3",
        )
        await ConfigCommand().handle(ctx)
        prefs = ChatPrefsStore(resolve_prefs_path(state_path))
        assert await prefs.get_default_engine(123) is None
        assert ConfigCommand.pop_late_toast("cb-3") == _STALE_TOAST

        ctx = _make_ctx(
            args_text="tg:pause", text="config:tg:pause", callback_query_id="cb-4"
        )
        ctx.trigger_manager = MagicMock()
        ctx.trigger_manager.cron_ids.return_value = []
        ctx.trigger_manager.webhook_count = 0
        ctx.trigger_manager.is_paused = False
        await ConfigCommand().handle(ctx)
        ctx.trigger_manager.pause.assert_not_called()
        assert ConfigCommand.pop_late_toast("cb-4") == "No crons or webhooks to pause"

    def test_only_state_dependent_changes_defer(self):
        assert ConfigCommand.defers_answer("pm:safe")
        assert ConfigCommand.defers_answer("ag:codex")
        assert ConfigCommand.defers_answer("tg:pause")
        assert not ConfigCommand.defers_answer("pm")
        assert not ConfigCommand.defers_answer("vb:on")


def test_ultra_tap_has_a_toast() -> None:
    """#846: every Reasoning button confirms what it set."""
    assert ConfigCommand.early_answer_toast("rs:ult") == "Reasoning: ultra"


# --- #423: Web search page (Codex) -----------------------------------------


def _ws_ctx(tmp_path, monkeypatch, args: str = "ws", catalogue=None) -> MagicMock:
    from tests.test_codex_reads import fixture_catalogue
    from untether.runners import codex_reads
    from untether.runners.codex import CodexRunner

    reads_seen: list[object] = []

    async def get_catalogue(runner, cwd):
        reads_seen.append(cwd)
        return catalogue or fixture_catalogue()

    monkeypatch.setattr(codex_reads, "get_catalogue", get_catalogue)
    ctx = _make_ctx(
        args_text=args,
        text=f"config:{args}",
        config_path=tmp_path / "prefs.json",
        default_engine="codex",
    )
    ctx.runtime.resolve_runner.return_value.runner = CodexRunner(
        codex_cmd="codex", extra_args=[]
    )
    ctx.runtime.resolve_run_cwd.return_value = None
    ctx.reads_seen = reads_seen
    return ctx


class TestWebSearch:
    @pytest.mark.anyio
    async def test_page_states_and_buttons(self, tmp_path, monkeypatch):
        ctx = _ws_ctx(tmp_path, monkeypatch)
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "<b>🌐 Web search</b>" in msg.text
        assert "Current: <b>Codex default</b>" in msg.text
        # Off can't stop ChatGPT app connectors from browsing; the page says so.
        assert "ChatGPT apps" in msg.text
        assert [d for d in _buttons_data(msg) if d.startswith("config:ws:")] == [
            "config:ws:def",
            "config:ws:live",
            "config:ws:off",
        ]
        assert ctx.reads_seen  # read on page open

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("action", "stored", "label"),
        [("live", True, "live"), ("off", False, "off"), ("def", None, "Codex default")],
    )
    async def test_taps_store_and_never_read(
        self, tmp_path, monkeypatch, action, stored, label
    ):
        from untether.telegram.chat_prefs import ChatPrefsStore, resolve_prefs_path
        from untether.telegram.engine_overrides import EngineOverrides

        prefs = ChatPrefsStore(resolve_prefs_path(tmp_path / "prefs.json"))
        await prefs.set_engine_override(
            123, "codex", EngineOverrides(web_search=True, model="m")
        )
        ctx = _ws_ctx(tmp_path, monkeypatch, args=f"ws:{action}")
        await ConfigCommand().handle(ctx)
        assert ctx.reads_seen == []
        override = await prefs.get_engine_override(123, "codex")
        assert override is not None and override.web_search is stored
        home = _last_edit_msg(ctx) if ctx.executor.edit.called else _last_send_msg(ctx)
        assert f"Web search: <b>{label}</b>" in home.text
        assert ConfigCommand.early_answer_toast(f"ws:{action}") is not None

    @pytest.mark.anyio
    async def test_hidden_when_the_provider_cannot_search(self, tmp_path, monkeypatch):
        import dataclasses

        from tests.test_codex_reads import fixture_catalogue, seed_catalogue

        no_search = dataclasses.replace(fixture_catalogue(), web_search_supported=False)
        ctx = _ws_ctx(tmp_path, monkeypatch, catalogue=no_search)
        await ConfigCommand().handle(ctx)
        msg = _last_edit_msg(ctx)
        assert "has no web search" in msg.text
        assert not [d for d in _buttons_data(msg) if d.startswith("config:ws:")]
        # Home: shown with no cached read, hidden once a read says no search.
        home = _make_ctx(config_path=tmp_path / "prefs.json", default_engine="codex")
        await ConfigCommand().handle(home)
        assert "config:ws" in _buttons_data(_last_send_msg(home))
        from untether.runners import codex_reads

        seed_catalogue()
        key = next(iter(codex_reads._CATALOGUE.values))
        at, _ = codex_reads._CATALOGUE.values[key]
        codex_reads._CATALOGUE.values[key] = (at, no_search)
        home = _make_ctx(config_path=tmp_path / "prefs.json", default_engine="codex")
        await ConfigCommand().handle(home)
        assert "config:ws" not in _buttons_data(_last_send_msg(home))
        assert "Web search:" not in _last_send_msg(home).text

    @pytest.mark.anyio
    async def test_managed_policy_limits_the_choices(self, tmp_path, monkeypatch):
        import dataclasses

        from tests.test_codex_reads import fixture_catalogue

        managed = dataclasses.replace(
            fixture_catalogue(), web_search_allowed=("disabled", "cached")
        )
        ctx = _ws_ctx(tmp_path, monkeypatch, catalogue=managed)
        await ConfigCommand().handle(ctx)
        assert [
            d for d in _buttons_data(_last_edit_msg(ctx)) if d.startswith("config:ws:")
        ] == ["config:ws:def", "config:ws:off"]

    @pytest.mark.anyio
    async def test_other_engines_get_the_guard(self, tmp_path):
        ctx = _make_ctx(
            args_text="ws",
            text="config:ws",
            config_path=tmp_path / "prefs.json",
            default_engine="claude",
        )
        await ConfigCommand().handle(ctx)
        assert "Available for Codex." in _last_edit_msg(ctx).text
        home = _make_ctx(config_path=tmp_path / "prefs.json", default_engine="claude")
        await ConfigCommand().handle(home)
        assert "config:ws" not in _buttons_data(_last_send_msg(home))


# ---------------------------------------------------------------------------
# #1528: a typed /config waits for an earlier settings change to land. Since
# #1539 the dispatch does the wait for every typed settings command
# (tests/test_settings_barrier.py); the handler itself never waits.
# ---------------------------------------------------------------------------


class TestSettingsBarrier:
    @pytest.mark.anyio
    async def test_config_tap_does_not_wait(self, tmp_path):
        import anyio

        from untether.telegram import settings_barrier

        release = anyio.Event()
        ctx = _make_ctx(
            args_text="home",
            text="config:home",
            config_path=tmp_path / "prefs.json",
            callback_query_id="cb-1",
        )
        ctx.message.message_id = 21
        async with anyio.create_task_group() as tg:
            settings_barrier.start_soon(tg, 123, 20, release.wait)
            with anyio.fail_after(1):
                await ConfigCommand().handle(ctx)
            ctx.executor.edit.assert_called_once()
            release.set()


@pytest.mark.anyio
async def test_followup_visible_on_codex_app_server_without_override(tmp_path):
    ctx = _app_server(
        _make_ctx(config_path=tmp_path / "prefs.json", default_engine="codex")
    )
    await ConfigCommand().handle(ctx)
    home = _last_send_msg(ctx)
    assert "Follow-up:" in home.text
    assert "config:fu" in _buttons_data(home)


@pytest.mark.anyio
async def test_followup_hidden_on_codex_exec_without_override(tmp_path):
    ctx = _make_ctx(config_path=tmp_path / "prefs.json", default_engine="codex")
    ctx.runtime.resolve_runner.return_value.runner.transport = "exec"
    await ConfigCommand().handle(ctx)
    home = _last_send_msg(ctx)
    assert "Follow-up:" not in home.text
    assert "config:fu" not in _buttons_data(home)
