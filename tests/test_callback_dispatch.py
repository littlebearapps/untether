"""Tests for callback query dispatch to command backends."""

from __future__ import annotations

import json
from functools import partial
from typing import Any
from unittest.mock import AsyncMock

import anyio
import pytest

from tests.telegram_fakes import FakeBot, FakeTransport, make_cfg
from untether.commands import CommandContext, CommandResult
from untether.runner_bridge import _EPHEMERAL_MSGS
from untether.telegram.bridge import TelegramBridgeConfig
from untether.telegram.commands import dispatch as dispatch_mod
from untether.telegram.commands.dispatch import _dispatch_callback, _parse_callback_data
from untether.telegram.types import TelegramCallbackQuery


class _StubScheduler:
    """Minimal scheduler stub for dispatch tests."""


class TestParseCallbackData:
    """Tests for _parse_callback_data function."""

    def test_simple_command(self) -> None:
        """Parse callback data with only command_id."""
        command_id, args_text = _parse_callback_data("ralph")
        assert command_id == "ralph"
        assert args_text == ""

    def test_command_with_single_arg(self) -> None:
        """Parse callback data with command_id and one argument."""
        command_id, args_text = _parse_callback_data("ralph:clarify")
        assert command_id == "ralph"
        assert args_text == "clarify"

    def test_command_with_multiple_args(self) -> None:
        """Parse callback data with command_id and multiple colon-separated args."""
        command_id, args_text = _parse_callback_data("ralph:clarify:123:abc")
        assert command_id == "ralph"
        assert args_text == "clarify:123:abc"

    def test_command_lowercase_normalization(self) -> None:
        """Ensure command_id is lowercased, args_text preserved."""
        command_id, args_text = _parse_callback_data("Ralph:Clarify")
        assert command_id == "ralph"
        assert args_text == "Clarify"

    def test_empty_args_after_colon(self) -> None:
        """Handle callback data with trailing colon (empty args)."""
        command_id, args_text = _parse_callback_data("ralph:")
        assert command_id == "ralph"
        assert args_text == ""

    def test_complex_args_with_special_chars(self) -> None:
        """Parse args containing special characters like = and &."""
        command_id, args_text = _parse_callback_data("mycommand:action=yes&id=42")
        assert command_id == "mycommand"
        assert args_text == "action=yes&id=42"

    def test_command_with_numbers(self) -> None:
        """Parse callback data with numeric command and args."""
        command_id, args_text = _parse_callback_data("cmd123:456")
        assert command_id == "cmd123"
        assert args_text == "456"

    def test_command_with_underscores(self) -> None:
        """Parse callback data with underscores in command and args."""
        command_id, args_text = _parse_callback_data("my_command:my_arg")
        assert command_id == "my_command"
        assert args_text == "my_arg"

    def test_command_with_dashes(self) -> None:
        """Parse callback data with dashes in command and args."""
        command_id, args_text = _parse_callback_data("my-command:my-arg")
        assert command_id == "my-command"
        assert args_text == "my-arg"

    def test_empty_string(self) -> None:
        """Handle empty callback data (edge case)."""
        command_id, args_text = _parse_callback_data("")
        assert command_id == ""
        assert args_text == ""

    def test_only_colon(self) -> None:
        """Handle callback data that is only a colon."""
        command_id, args_text = _parse_callback_data(":")
        assert command_id == ""
        assert args_text == ""

    def test_whitespace_preserved(self) -> None:
        """Whitespace in args should be preserved."""
        command_id, args_text = _parse_callback_data("cmd:arg with spaces")
        assert command_id == "cmd"
        assert args_text == "arg with spaces"

    def test_json_like_args(self) -> None:
        """Parse args that look like JSON (no nested colons in this example)."""
        command_id, args_text = _parse_callback_data('cmd:{"key":"value"}')
        assert command_id == "cmd"
        # First split at : means args_text contains full JSON after first colon
        assert args_text == '{"key":"value"}'

    def test_url_like_args(self) -> None:
        """Parse args containing URL-like patterns with colons."""
        command_id, args_text = _parse_callback_data("cmd:https://example.com")
        assert command_id == "cmd"
        assert args_text == "https://example.com"


class TestParseCallbackDataEdgeCases:
    """Edge case tests for _parse_callback_data."""

    def test_unicode_command(self) -> None:
        """Handle unicode characters in command_id (lowercased)."""
        command_id, args_text = _parse_callback_data("Ümläut:arg")
        assert command_id == "ümläut"
        assert args_text == "arg"

    def test_unicode_args(self) -> None:
        """Handle unicode characters in args (preserved)."""
        command_id, args_text = _parse_callback_data("cmd:日本語")
        assert command_id == "cmd"
        assert args_text == "日本語"

    def test_very_long_args(self) -> None:
        """Handle very long argument strings."""
        long_arg = "x" * 1000
        command_id, args_text = _parse_callback_data(f"cmd:{long_arg}")
        assert command_id == "cmd"
        assert args_text == long_arg

    def test_multiple_colons_in_args(self) -> None:
        """Ensure only first colon is used as delimiter."""
        command_id, args_text = _parse_callback_data("cmd:a:b:c:d")
        assert command_id == "cmd"
        assert args_text == "a:b:c:d"


# ---------------------------------------------------------------------------
# _dispatch_callback toast tests
# ---------------------------------------------------------------------------


class _StubBackend:
    """Minimal command backend for dispatch tests."""

    id = "test_cmd"
    description = "stub"

    def __init__(
        self, result: CommandResult | None = None, *, raise_exc: Exception | None = None
    ):
        self._result = result
        self._raise_exc = raise_exc
        self._handle_called = 0

    async def handle(self, ctx: CommandContext) -> CommandResult | None:
        self._handle_called += 1
        if self._raise_exc is not None:
            raise self._raise_exc
        return self._result


def _make_callback_query(data: str = "test_cmd:args") -> TelegramCallbackQuery:
    import time

    return TelegramCallbackQuery(
        transport="telegram",
        chat_id=123,
        message_id=42,
        callback_query_id="cb-123",
        data=data,
        sender_id=1,
        received_at=time.monotonic(),  # the test's clock
    )


@pytest.mark.anyio
async def test_dispatch_callback_registers_ephemeral_with_callback_query_id(
    monkeypatch,
) -> None:
    """With callback_query_id, result is sent as persistent message AND registered for cleanup."""
    transport = FakeTransport()
    cfg = make_cfg(transport)
    bot: FakeBot = cfg.bot  # type: ignore[assignment]
    backend = _StubBackend(CommandResult(text="Approved permission request"))
    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: backend)

    # Clean registry before test
    _EPHEMERAL_MSGS.clear()

    await _dispatch_callback(
        cfg,
        _make_callback_query(),
        "test_cmd",
        "args",
        None,  # thread_id
        {},  # running_tasks
        AsyncMock(),  # scheduler
        None,  # on_thread_known
        False,  # stateful_mode
        None,  # default_engine_override
        "cb-123",  # callback_query_id
    )

    # Persistent message sent
    assert any("Approved" in s["message"].text for s in transport.send_calls)
    # Callback answered to clear spinner
    assert len(bot.callback_calls) == 1
    # Feedback message registered as ephemeral (keyed by chat_id, progress_message_id)
    assert (123, 42) in _EPHEMERAL_MSGS
    assert len(_EPHEMERAL_MSGS[(123, 42)]) == 1

    _EPHEMERAL_MSGS.clear()


@pytest.mark.anyio
async def test_dispatch_callback_no_ephemeral_without_callback_query_id(
    monkeypatch,
) -> None:
    """Without callback_query_id, result is sent as persistent message, NOT registered."""
    transport = FakeTransport()
    cfg = make_cfg(transport)
    bot: FakeBot = cfg.bot  # type: ignore[assignment]
    backend = _StubBackend(CommandResult(text="Approved permission request"))
    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: backend)

    _EPHEMERAL_MSGS.clear()

    await _dispatch_callback(
        cfg,
        _make_callback_query(),
        "test_cmd",
        "args",
        None,
        {},
        AsyncMock(),
        None,
        False,
        None,
        # No callback_query_id
    )

    # Persistent message sent
    assert any("Approved" in s["message"].text for s in transport.send_calls)
    # No callback answer
    assert len(bot.callback_calls) == 0
    # NOT registered as ephemeral
    assert (123, 42) not in _EPHEMERAL_MSGS


@pytest.mark.anyio
async def test_dispatch_callback_answers_on_error(monkeypatch) -> None:
    """On command error, callback is still answered to clear loading spinner."""
    transport = FakeTransport()
    cfg = make_cfg(transport)
    bot: FakeBot = cfg.bot  # type: ignore[assignment]
    backend = _StubBackend(raise_exc=RuntimeError("boom"))
    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: backend)

    await _dispatch_callback(
        cfg,
        _make_callback_query(),
        "test_cmd",
        "args",
        None,
        {},
        AsyncMock(),
        None,
        False,
        None,
        "cb-123",
    )

    # Callback should be answered even on error
    assert len(bot.callback_calls) >= 1
    assert bot.callback_calls[0]["text"] is not None
    assert "boom" in bot.callback_calls[0]["text"]


@pytest.mark.anyio
async def test_dispatch_callback_answers_when_result_is_none(monkeypatch) -> None:
    """When command returns None, callback is still answered (via finally)."""
    transport = FakeTransport()
    cfg = make_cfg(transport)
    bot: FakeBot = cfg.bot  # type: ignore[assignment]
    backend = _StubBackend(result=None)
    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: backend)

    await _dispatch_callback(
        cfg,
        _make_callback_query(),
        "test_cmd",
        "args",
        None,
        {},
        AsyncMock(),
        None,
        False,
        None,
        "cb-123",
    )

    # Callback should be answered via finally block (no text, just clear spinner)
    assert len(bot.callback_calls) == 1
    assert bot.callback_calls[0]["text"] is None


# ---------------------------------------------------------------------------
# Early callback answering tests
# ---------------------------------------------------------------------------


class _EarlyAnswerBackend:
    """Backend that supports early callback answering."""

    id = "early_cmd"
    description = "early answer stub"
    answer_early = True

    def __init__(self, toast: str | None, result: CommandResult | None = None):
        self._toast = toast
        self._result = result

    def early_answer_toast(self, args_text: str) -> str | None:
        return self._toast

    async def handle(self, ctx: CommandContext) -> CommandResult | None:
        return self._result


@pytest.mark.anyio
async def test_early_answer_clears_spinner_before_handle(monkeypatch) -> None:
    """When answer_early=True and toast is returned, callback is answered before handle()."""
    transport = FakeTransport()
    cfg = make_cfg(transport)
    bot: FakeBot = cfg.bot  # type: ignore[assignment]
    backend = _EarlyAnswerBackend(toast="Approved", result=CommandResult(text="Done"))
    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: backend)

    await _dispatch_callback(
        cfg,
        _make_callback_query(),
        "early_cmd",
        "args",
        None,
        {},
        AsyncMock(),
        None,
        False,
        None,
        "cb-123",
    )

    # Should be answered exactly once (early answer, not double-answered in finally)
    assert len(bot.callback_calls) == 1
    assert bot.callback_calls[0]["text"] == "Approved"


@pytest.mark.anyio
async def test_early_answer_fires_before_slow_handle(monkeypatch) -> None:
    """#247: early-answer must reach answerCallbackQuery before backend.handle()
    does any blocking work. Telegram's 30 s callback window starts when the user
    presses the button; if handle() writes slowly to a PTY before we answer,
    the client sees BotResponseTimeoutError. This regression test asserts the
    ordering invariant (answer call happens at a monotonic timestamp strictly
    earlier than the first instant handle() observes)."""
    import time as _time

    transport = FakeTransport()
    cfg = make_cfg(transport)
    bot: FakeBot = cfg.bot  # type: ignore[assignment]
    handle_entered_at: dict[str, float] = {}
    answer_called_at: dict[str, float] = {}

    class _SlowHandleBackend:
        id = "slow_cmd"
        description = "slow handle stub"
        answer_early = True

        def early_answer_toast(self, args_text: str) -> str | None:
            return "Approved"

        async def handle(self, ctx: CommandContext) -> CommandResult | None:
            handle_entered_at["t"] = _time.monotonic()
            await anyio.sleep(0.05)
            return CommandResult(text="ok")

    backend = _SlowHandleBackend()

    orig_answer = bot.answer_callback_query

    async def _timed_answer(query_id, text=None):
        answer_called_at.setdefault("t", _time.monotonic())
        return await orig_answer(query_id, text=text)

    bot.answer_callback_query = _timed_answer  # type: ignore[assignment]
    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: backend)

    await _dispatch_callback(
        cfg,
        _make_callback_query(),
        "slow_cmd",
        "args",
        None,
        {},
        AsyncMock(),
        None,
        False,
        None,
        "cb-timing",
    )

    assert "t" in answer_called_at
    assert "t" in handle_entered_at
    assert answer_called_at["t"] < handle_entered_at["t"], (
        "early-answer must call answerCallbackQuery strictly before "
        "backend.handle() runs any code (#247)"
    )
    # Early answer + no second answer in finally.
    assert len(bot.callback_calls) == 1
    assert bot.callback_calls[0]["text"] == "Approved"


@pytest.mark.anyio
async def test_early_answer_none_toast_falls_through(monkeypatch) -> None:
    """When early_answer_toast returns None, callback is answered in finally (no toast)."""
    transport = FakeTransport()
    cfg = make_cfg(transport)
    bot: FakeBot = cfg.bot  # type: ignore[assignment]
    backend = _EarlyAnswerBackend(toast=None, result=None)
    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: backend)

    await _dispatch_callback(
        cfg,
        _make_callback_query(),
        "early_cmd",
        "args",
        None,
        {},
        AsyncMock(),
        None,
        False,
        None,
        "cb-123",
    )

    # Answered once in finally, no toast text
    assert len(bot.callback_calls) == 1
    assert bot.callback_calls[0]["text"] is None


@pytest.mark.anyio
async def test_no_early_answer_without_attribute(monkeypatch) -> None:
    """Backends without answer_early don't get early answering."""
    transport = FakeTransport()
    cfg = make_cfg(transport)
    bot: FakeBot = cfg.bot  # type: ignore[assignment]
    backend = _StubBackend(result=None)
    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: backend)

    await _dispatch_callback(
        cfg,
        _make_callback_query(),
        "test_cmd",
        "args",
        None,
        {},
        AsyncMock(),
        None,
        False,
        None,
        "cb-123",
    )

    # Only finally-block answer, no early toast
    assert len(bot.callback_calls) == 1
    assert bot.callback_calls[0]["text"] is None


# ---------------------------------------------------------------------------
# #148: skip_reply sends via transport without reply_to
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_dispatch_callback_skip_reply_sends_without_reply_to(
    monkeypatch,
) -> None:
    """skip_reply=True sends message via transport without reply_to_message_id.

    This prevents 'message to be replied not found' when the callback's
    message (e.g. an outline message) has been deleted.
    """
    transport = FakeTransport()
    cfg = make_cfg(transport)
    backend = _StubBackend(
        CommandResult(text="✅ Plan approved", notify=True, skip_reply=True)
    )
    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: backend)

    await _dispatch_callback(
        cfg,
        _make_callback_query(),
        "test_cmd",
        "args",
        None,
        {},
        AsyncMock(),
        None,
        False,
        None,
        "cb-123",
    )

    # Message was sent
    assert len(transport.send_calls) == 1
    call = transport.send_calls[0]
    assert "Plan approved" in call["message"].text
    # The send went directly to the transport (not via executor) so
    # reply_to must be None — not the callback's message_id (42).
    options = call["options"]
    assert options is not None
    assert options.reply_to is None


# ---------------------------------------------------------------------------
# Callback sender validation (#192)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_callback_rejected_for_unauthorised_sender() -> None:
    """In groups, callback from a user not in allowed_user_ids is rejected."""
    transport = FakeTransport()
    cfg = make_cfg(transport)
    cfg = TelegramBridgeConfig(
        bot=cfg.bot,
        runtime=cfg.runtime,
        chat_id=cfg.chat_id,
        startup_msg="",
        exec_cfg=cfg.exec_cfg,
        allowed_user_ids=(999,),  # only user 999 allowed
    )
    bot: FakeBot = cfg.bot  # type: ignore[assignment]
    backend = _StubBackend(CommandResult(text="Should not reach"))

    # sender_id=1 is NOT in allowed_user_ids=(999,)
    query = _make_callback_query("test_cmd:args")

    from unittest.mock import patch

    with patch("untether.telegram.commands.dispatch.get_command", return_value=backend):
        await _dispatch_callback(
            cfg,
            query,
            "test_cmd",
            "args",
            thread_id=None,
            running_tasks={},
            scheduler=_StubScheduler(),
            on_thread_known=None,
            stateful_mode=False,
            default_engine_override=None,
            callback_query_id="cb-123",
        )

    # Backend should NOT have been called
    assert backend._handle_called == 0
    # Callback should be answered with rejection
    assert len(bot.callback_calls) == 1
    assert bot.callback_calls[0]["text"] == "Not authorised"
    # No messages sent
    assert len(transport.send_calls) == 0


@pytest.mark.anyio
async def test_callback_allowed_for_authorised_sender() -> None:
    """Callback from a user in allowed_user_ids proceeds normally."""
    transport = FakeTransport()
    cfg = make_cfg(transport)
    cfg = TelegramBridgeConfig(
        bot=cfg.bot,
        runtime=cfg.runtime,
        chat_id=cfg.chat_id,
        startup_msg="",
        exec_cfg=cfg.exec_cfg,
        allowed_user_ids=(1,),  # sender_id=1 IS allowed
    )
    backend = _StubBackend(CommandResult(text="Approved"))

    query = _make_callback_query("test_cmd:args")

    from unittest.mock import patch

    with patch("untether.telegram.commands.dispatch.get_command", return_value=backend):
        await _dispatch_callback(
            cfg,
            query,
            "test_cmd",
            "args",
            thread_id=None,
            running_tasks={},
            scheduler=_StubScheduler(),
            on_thread_known=None,
            stateful_mode=False,
            default_engine_override=None,
            callback_query_id="cb-123",
        )

    # Backend should have been called
    assert backend._handle_called == 1


@pytest.mark.anyio
async def test_callback_allowed_when_no_user_restriction() -> None:
    """When allowed_user_ids is empty, all senders are allowed (default)."""
    transport = FakeTransport()
    cfg = make_cfg(transport)  # default: allowed_user_ids=()
    backend = _StubBackend(CommandResult(text="OK"))

    query = _make_callback_query("test_cmd:args")

    from unittest.mock import patch

    with patch("untether.telegram.commands.dispatch.get_command", return_value=backend):
        await _dispatch_callback(
            cfg,
            query,
            "test_cmd",
            "args",
            thread_id=None,
            running_tasks={},
            scheduler=_StubScheduler(),
            on_thread_known=None,
            stateful_mode=False,
            default_engine_override=None,
            callback_query_id="cb-123",
        )

    assert backend._handle_called == 1


# ---------------------------------------------------------------------------
# #389: CommandContext carries the live files.deny_globs
# ---------------------------------------------------------------------------


class _CapturingBackend:
    id = "test_cmd"
    description = "stub"

    def __init__(self) -> None:
        self.contexts: list[CommandContext] = []

    async def handle(self, ctx: CommandContext) -> CommandResult | None:
        self.contexts.append(ctx)
        return None


def _with_deny_globs(cfg: TelegramBridgeConfig, globs: list[str]) -> None:
    # In-place swap mirrors TelegramBridgeConfig.update_from (hot reload).
    cfg.files = cfg.files.model_copy(update={"deny_globs": globs})


@pytest.mark.anyio
async def test_callback_context_carries_file_deny_globs(monkeypatch) -> None:
    cfg = make_cfg(FakeTransport())
    backend = _CapturingBackend()
    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: backend)

    async def _dispatch() -> None:
        await _dispatch_callback(
            cfg,
            _make_callback_query(),
            "test_cmd",
            "args",
            None,
            {},
            AsyncMock(),
            None,
            False,
            None,
            "cb-123",
        )

    _with_deny_globs(cfg, ["x/**"])
    await _dispatch()
    _with_deny_globs(cfg, ["y/**", "z"])
    await _dispatch()

    assert backend.contexts[0].file_deny_globs == ("x/**",)
    assert backend.contexts[1].file_deny_globs == ("y/**", "z")


@pytest.mark.anyio
async def test_command_context_carries_file_deny_globs(monkeypatch) -> None:
    from untether.telegram.commands.dispatch import _dispatch_command
    from untether.telegram.types import TelegramIncomingMessage

    cfg = make_cfg(FakeTransport())
    backend = _CapturingBackend()
    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: backend)
    msg = TelegramIncomingMessage(
        transport="telegram",
        chat_id=123,
        message_id=7,
        text="/test_cmd",
        reply_to_message_id=None,
        reply_to_text=None,
        sender_id=1,
    )

    async def _dispatch() -> None:
        await _dispatch_command(
            cfg,
            msg,
            "/test_cmd",
            "test_cmd",
            "",
            {},
            AsyncMock(),
            None,
            False,
            None,
            None,
        )

    _with_deny_globs(cfg, ["x/**"])
    await _dispatch()
    _with_deny_globs(cfg, ["w"])
    await _dispatch()

    assert [c.file_deny_globs for c in backend.contexts] == [("x/**",), ("w",)]


@pytest.mark.anyio
async def test_950_command_context_carries_engine_default_and_context(
    monkeypatch,
) -> None:
    """#950: a command sees the topic/chat engine default and the ambient
    (topic/chat-bound) context a plain prompt in that chat would use."""
    from untether.context import RunContext
    from untether.telegram.commands.dispatch import _dispatch_command
    from untether.telegram.types import TelegramIncomingMessage

    cfg = make_cfg(FakeTransport())
    backend = _CapturingBackend()
    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: backend)
    msg = TelegramIncomingMessage(
        transport="telegram",
        chat_id=123,
        message_id=7,
        text="/test_cmd",
        reply_to_message_id=None,
        reply_to_text=None,
        sender_id=1,
    )
    ambient = RunContext(project="beta", branch="feat")
    await _dispatch_command(
        cfg,
        msg,
        "/test_cmd",
        "test_cmd",
        "",
        {},
        AsyncMock(),
        None,
        False,
        "opencode",
        None,
        ambient_context=ambient,
    )
    await _dispatch_command(
        cfg, msg, "/test_cmd", "test_cmd", "", {}, AsyncMock(), None, False, None, None
    )

    assert backend.contexts[0].default_engine_override == "opencode"
    assert backend.contexts[0].ambient_context == ambient
    assert backend.contexts[1].default_engine_override is None
    assert backend.contexts[1].ambient_context is None


@pytest.mark.anyio
async def test_997_callback_context_carries_the_ambient_context(monkeypatch) -> None:
    """#997: a button tap sees the same ambient (topic/chat `/ctx`) context
    as the command that drew the button; without a resolver, or when the
    lookup fails, it is ``None`` and the tap is still handled."""
    from structlog.testing import capture_logs

    from untether.context import RunContext

    cfg = make_cfg(FakeTransport())
    backend = _CapturingBackend()
    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: backend)
    ambient = RunContext(project="beta", branch="feat")

    async def resolve() -> RunContext | None:
        return ambient

    async def broken() -> RunContext | None:
        raise OSError("prefs unreadable")

    async def tap(**kw) -> None:
        await _dispatch_callback(
            cfg,
            _make_callback_query(),
            "test_cmd",
            "args",
            None,
            {},
            AsyncMock(),
            None,
            False,
            None,
            "cb-123",
            **kw,
        )

    await tap(ambient_context_resolver=resolve)
    await tap()
    with capture_logs() as logs:
        await tap(ambient_context_resolver=broken)

    assert [c.ambient_context for c in backend.contexts] == [ambient, None, None]
    assert [e for e in logs if e["event"] == "callback.ambient_context_failed"]


@pytest.mark.anyio
async def test_997_early_answer_is_not_held_by_the_context_lookup(monkeypatch) -> None:
    """The spinner is cleared before the context is looked up (#247)."""
    cfg = make_cfg(FakeTransport())
    bot: FakeBot = cfg.bot  # type: ignore[assignment]
    backend = _CapturingBackend()
    backend.answer_early = True  # type: ignore[attr-defined]
    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: backend)
    answered_before: list[int] = []

    async def resolve() -> None:
        answered_before.append(len(bot.callback_calls))

    await _dispatch_callback(
        cfg,
        _make_callback_query(),
        "test_cmd",
        "args",
        None,
        {},
        AsyncMock(),
        None,
        False,
        None,
        "cb-123",
        ambient_context_resolver=resolve,
    )

    assert answered_before == [1]


# ---------------------------------------------------------------------------
# #418 — CommandResult.attachment is delivered as a Telegram document
# ---------------------------------------------------------------------------


class _AttachmentBackend:
    id = "test_cmd"
    description = "stub"

    def __init__(self, result: CommandResult) -> None:
        self.result = result

    async def handle(self, ctx: CommandContext) -> CommandResult | None:
        return self.result


class _FailingDocBot(FakeBot):
    async def send_document(self, *args, **kwargs):  # type: ignore[override]
        # records the call, then reports the upload as failed (None)
        await super().send_document(*args, **kwargs)


def _attachment_result(text: str = "📄 summary", **kwargs) -> CommandResult:
    from untether.commands import CommandAttachment

    return CommandResult(
        text=text,
        attachment=CommandAttachment(
            filename="export.md", content=b"# full transcript", fallback_text="preview"
        ),
        **kwargs,
    )


async def _dispatch_attachment(
    monkeypatch, cfg, result: CommandResult, *, thread_id: int | None = None
) -> None:
    from untether.telegram.commands.dispatch import _dispatch_command
    from untether.telegram.types import TelegramIncomingMessage

    backend = _AttachmentBackend(result)
    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: backend)
    msg = TelegramIncomingMessage(
        transport="telegram",
        chat_id=123,
        message_id=7,
        text="/test_cmd",
        reply_to_message_id=None,
        reply_to_text=None,
        sender_id=1,
        thread_id=thread_id,
    )
    await _dispatch_command(
        cfg, msg, "/test_cmd", "test_cmd", "", {}, AsyncMock(), None, False, None, None
    )


@pytest.mark.anyio
async def test_418_dispatch_sends_document_via_bot(monkeypatch) -> None:
    from structlog.testing import capture_logs

    transport = FakeTransport()
    cfg = make_cfg(transport)
    with capture_logs() as logs:
        await _dispatch_attachment(monkeypatch, cfg, _attachment_result())
    assert len(cfg.bot.document_calls) == 1
    call = cfg.bot.document_calls[0]
    assert call["chat_id"] == 123
    assert call["filename"] == "export.md"
    assert call["content"] == b"# full transcript"
    assert call["caption"] == "📄 summary"
    assert call["reply_to_message_id"] == 7
    assert call["message_thread_id"] is None
    assert call["disable_notification"] is False
    assert transport.send_calls == []
    sent = [e for e in logs if e["event"] == "command.attachment_sent"]
    assert len(sent) == 1 and sent[0]["size_bytes"] == len(b"# full transcript")


@pytest.mark.anyio
async def test_418_dispatch_caption_truncated(monkeypatch) -> None:
    cfg = make_cfg(FakeTransport())
    await _dispatch_attachment(monkeypatch, cfg, _attachment_result("x" * 2000))
    caption = cfg.bot.document_calls[0]["caption"]
    assert len(caption) == 1024
    assert caption.endswith("…")


def test_418_fit_caption_counts_utf16_units() -> None:
    from untether.runner_bridge import _utf16_len
    from untether.telegram.commands.dispatch import _fit_caption

    text = "😀" * 1000  # 2 UTF-16 units each
    cut = _fit_caption(text)
    assert _utf16_len(cut) <= 1024
    assert cut.endswith("…")
    assert _fit_caption("short") == "short"


@pytest.mark.anyio
async def test_418_dispatch_upload_failure_falls_back(monkeypatch) -> None:
    from structlog.testing import capture_logs

    transport = FakeTransport()
    cfg = make_cfg(transport)
    cfg.bot = _FailingDocBot()
    with capture_logs() as logs:
        await _dispatch_attachment(monkeypatch, cfg, _attachment_result())
    assert len(transport.send_calls) == 1
    assert transport.send_calls[0]["message"].text == "preview"
    failed = [e for e in logs if e["event"] == "command.attachment_failed"]
    assert len(failed) == 1 and failed[0]["log_level"] == "warning"


@pytest.mark.anyio
async def test_418_dispatch_too_large_falls_back(monkeypatch) -> None:
    from structlog.testing import capture_logs

    monkeypatch.setattr(dispatch_mod, "_DOCUMENT_MAX_BYTES", 10)
    transport = FakeTransport()
    cfg = make_cfg(transport)
    with capture_logs() as logs:
        await _dispatch_attachment(monkeypatch, cfg, _attachment_result())
    assert cfg.bot.document_calls == []
    assert [c["message"].text for c in transport.send_calls] == ["preview"]
    assert [e for e in logs if e["event"] == "command.attachment_too_large"]


def test_418_document_cap_is_10_mb() -> None:
    assert dispatch_mod._DOCUMENT_MAX_BYTES == 10 * 1024 * 1024


@pytest.mark.anyio
async def test_418_dispatch_skip_reply_attachment(monkeypatch) -> None:
    cfg = make_cfg(FakeTransport())
    await _dispatch_attachment(
        monkeypatch, cfg, _attachment_result(skip_reply=True, notify=False)
    )
    call = cfg.bot.document_calls[0]
    assert call["reply_to_message_id"] is None
    assert call["disable_notification"] is True


@pytest.mark.anyio
async def test_418_dispatch_without_attachment_sends_text(monkeypatch) -> None:
    transport = FakeTransport()
    cfg = make_cfg(transport)
    await _dispatch_attachment(monkeypatch, cfg, CommandResult(text="plain"))
    assert cfg.bot.document_calls == []
    assert [c["message"].text for c in transport.send_calls] == ["plain"]


@pytest.mark.anyio
async def test_418_forum_thread_routed(monkeypatch) -> None:
    cfg = make_cfg(FakeTransport())
    await _dispatch_attachment(monkeypatch, cfg, _attachment_result(), thread_id=10)
    assert cfg.bot.document_calls[0]["message_thread_id"] == 10


# ---------------------------------------------------------------------------
# #685 — the claude_control early toast reads (and reserves) the request
# ---------------------------------------------------------------------------


@pytest.fixture
def control_registries():
    from untether.runners import claude as claude_mod

    def _wipe() -> None:
        for reg in (
            claude_mod._ACTIVE_RUNNERS,
            claude_mod._SESSION_STDIN,
            claude_mod._REQUEST_TO_SESSION,
            claude_mod._REQUEST_TO_INPUT,
            claude_mod._REQUEST_TO_TOOL_NAME,
            claude_mod._HANDLED_REQUESTS,
            claude_mod._INFLIGHT_CONTROL_RESPONSES,
        ):
            reg.clear()

    _wipe()
    _EPHEMERAL_MSGS.clear()
    yield claude_mod
    _wipe()
    _EPHEMERAL_MSGS.clear()


def _register_request(claude_mod, request_id: str) -> AsyncMock:
    session_id = "sess-dispatch-685"
    claude_mod._ACTIVE_RUNNERS[session_id] = (
        claude_mod.ClaudeRunner(claude_cmd="claude"),
        0.0,
    )
    stdin = AsyncMock()
    claude_mod._SESSION_STDIN[session_id] = stdin
    claude_mod._REQUEST_TO_SESSION[request_id] = session_id
    claude_mod._REQUEST_TO_INPUT[request_id] = {}
    claude_mod._REQUEST_TO_TOOL_NAME[request_id] = "Bash"
    return stdin


async def _dispatch_control(cfg, data: str, callback_query_id: str) -> None:
    command_id, args_text = _parse_callback_data(data)
    await _dispatch_callback(
        cfg,
        _make_callback_query(data),
        command_id,
        args_text,
        None,
        {},
        AsyncMock(),
        None,
        False,
        None,
        callback_query_id,
    )


@pytest.mark.anyio
async def test_685_claude_control_early_toast_uses_registry(
    monkeypatch, control_registries
) -> None:
    from untether.telegram.commands.claude_control import ClaudeControlCommand

    claude_mod = control_registries
    claude_mod.mark_request_handled("req-done", action="approve", channel_id=123)
    transport = FakeTransport()
    cfg = make_cfg(transport)
    bot: FakeBot = cfg.bot  # type: ignore[assignment]
    monkeypatch.setattr(
        dispatch_mod, "get_command", lambda *a, **kw: ClaudeControlCommand()
    )

    await _dispatch_control(cfg, "claude_control:approve:req-done", "cb-late")

    # #945: toast-only — no chat line queued ahead of the keyboard swap.
    assert [c["text"] for c in bot.callback_calls] == ["Already answered — approved"]
    assert transport.send_calls == []


@pytest.mark.anyio
async def test_685_dispatch_reserves_claim_before_early_answer(
    monkeypatch, control_registries
) -> None:
    """Two taps started together: the first toasts Approved, the second
    Already answered — decided before either early answer is awaited."""
    from untether.telegram.commands.claude_control import ClaudeControlCommand

    claude_mod = control_registries
    stdin = _register_request(claude_mod, "req-both")
    transport = FakeTransport()
    cfg = make_cfg(transport)
    bot: FakeBot = cfg.bot  # type: ignore[assignment]
    monkeypatch.setattr(
        dispatch_mod, "get_command", lambda *a, **kw: ClaudeControlCommand()
    )
    gate = anyio.Event()
    toasts: dict[str, str | None] = {}
    orig_answer = bot.answer_callback_query

    async def _gated_answer(query_id, text=None):
        toasts.setdefault(query_id, text)
        await gate.wait()
        return await orig_answer(query_id, text=text)

    bot.answer_callback_query = _gated_answer  # type: ignore[assignment]

    async with anyio.create_task_group() as tg:
        tg.start_soon(_dispatch_control, cfg, "claude_control:approve:req-both", "cb-1")
        tg.start_soon(_dispatch_control, cfg, "claude_control:approve:req-both", "cb-2")
        for _ in range(50):
            await anyio.lowlevel.checkpoint()
            if len(toasts) == 2:
                break
        gate.set()

    assert toasts == {"cb-1": "Approved", "cb-2": "Already answered — approved"}
    assert stdin.send.await_count == 1
    assert claude_mod._INFLIGHT_CONTROL_RESPONSES == {}


@pytest.mark.anyio
async def test_685_claim_released_when_handle_raises(
    monkeypatch, control_registries
) -> None:
    from untether.runners.claude import ControlRequestStatus
    from untether.telegram.commands.claude_control import ClaudeControlCommand

    claude_mod = control_registries
    _register_request(claude_mod, "req-boom")
    cfg = make_cfg(FakeTransport())

    class _Exploding(ClaudeControlCommand):
        async def handle(self, ctx: CommandContext) -> CommandResult | None:
            raise RuntimeError("boom")

    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: _Exploding())

    await _dispatch_control(cfg, "claude_control:approve:req-boom", "cb-boom")

    assert claude_mod._INFLIGHT_CONTROL_RESPONSES == {}
    lookup = claude_mod.classify_control_request("req-boom")
    assert lookup.status is ControlRequestStatus.PENDING


@pytest.mark.anyio
async def test_388_dispatch_foreign_chat_tap_gets_not_found(
    monkeypatch, control_registries
) -> None:
    """#388: a claude_control callback from chat 123 for a request whose
    buttons were posted in chat 111 reads as expired and writes nothing."""
    from structlog.testing import capture_logs

    from untether.telegram.commands.claude_control import ClaudeControlCommand

    claude_mod = control_registries
    stdin = _register_request(claude_mod, "req-388")
    claude_mod._REQUEST_TO_CHANNEL["req-388"] = 111
    transport = FakeTransport()
    cfg = make_cfg(transport)
    bot: FakeBot = cfg.bot  # type: ignore[assignment]
    monkeypatch.setattr(
        dispatch_mod, "get_command", lambda *a, **kw: ClaudeControlCommand()
    )

    with capture_logs() as logs:
        await _dispatch_control(cfg, "claude_control:approve:req-388", "cb-388")

    assert [c["text"] for c in bot.callback_calls] == ["This request has expired"]
    assert stdin.send.await_count == 0
    assert "req-388" in claude_mod._REQUEST_TO_SESSION
    assert "req-388" not in claude_mod._INFLIGHT_CONTROL_RESPONSES
    nf = [r for r in logs if r.get("event") == "claude_control.not_found"]
    assert nf and nf[0]["reason"] == "channel_mismatch"
    assert nf[0]["channel_id"] == 123
    assert nf[0]["origin_channel_id"] == 111


# ---------------------------------------------------------------------------
# #388 phase 2 — opt-in "only the originator can approve"
# ---------------------------------------------------------------------------


def _originator_setup(monkeypatch, claude_mod, *, enabled: bool, originator):
    from untether.telegram.commands.claude_control import ClaudeControlCommand

    stdin = _register_request(claude_mod, "req-orig")
    if originator is not None:
        claude_mod._REQUEST_TO_ORIGINATOR["req-orig"] = originator
    transport = FakeTransport()
    cfg = make_cfg(transport)
    cfg.approval_originator_only = enabled
    monkeypatch.setattr(
        dispatch_mod, "get_command", lambda *a, **kw: ClaudeControlCommand()
    )
    return cfg, transport, stdin


@pytest.mark.anyio
async def test_388_originator_only_rejects_other_user(
    monkeypatch, control_registries
) -> None:
    from structlog.testing import capture_logs

    from untether.telegram.approval_originator import NOT_ORIGINATOR_TEXT

    claude_mod = control_registries
    cfg, transport, stdin = _originator_setup(
        monkeypatch, claude_mod, enabled=True, originator=2
    )
    bot: FakeBot = cfg.bot  # type: ignore[assignment]

    with capture_logs() as logs:
        await _dispatch_control(cfg, "claude_control:approve:req-orig", "cb-o1")

    assert [c["text"] for c in bot.callback_calls] == [NOT_ORIGINATOR_TEXT]
    assert stdin.send.await_count == 0
    assert "req-orig" in claude_mod._REQUEST_TO_SESSION
    assert claude_mod._INFLIGHT_CONTROL_RESPONSES == {}
    assert transport.send_calls == []
    warn = [r for r in logs if r.get("event") == "callback.not_originator"]
    assert len(warn) == 1
    assert warn[0]["log_level"] == "warning"
    assert warn[0]["sender_id"] == 1
    assert warn[0]["originator_id"] == 2
    assert warn[0]["request_id"] == "req-orig"
    assert warn[0]["chat_id"] == 123


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("enabled", "originator"),
    [(True, 1), (True, None), (False, 2)],
    ids=["same-user", "no-originator", "setting-off"],
)
async def test_388_originator_only_allows(
    monkeypatch, control_registries, enabled, originator
) -> None:
    """The originator, a run with no human originator (cron/webhook/at/loop)
    and the default (off) all approve as before."""
    claude_mod = control_registries
    cfg, _transport, stdin = _originator_setup(
        monkeypatch, claude_mod, enabled=enabled, originator=originator
    )
    bot: FakeBot = cfg.bot  # type: ignore[assignment]

    await _dispatch_control(cfg, "claude_control:approve:req-orig", "cb-o2")

    assert [c["text"] for c in bot.callback_calls] == ["Approved"]
    assert stdin.send.await_count == 1


@pytest.mark.anyio
async def test_388_originator_only_rejects_ask_option_tap(
    monkeypatch, control_registries
) -> None:
    """An AskUserQuestion option tap from another user is refused and the
    flow is left untouched."""
    from untether.telegram.approval_originator import NOT_ORIGINATOR_TEXT
    from untether.telegram.commands.ask_question import AskQuestionCommand

    claude_mod = control_registries
    _register_request(claude_mod, "req-ask")
    claude_mod._REQUEST_TO_ORIGINATOR["req-ask"] = 2
    flow = claude_mod.AskQuestionState(
        request_id="req-ask",
        channel_id=123,
        questions=[{"question": "Pick?", "options": [{"label": "A"}]}],
    )
    claude_mod._ASK_QUESTION_FLOWS["req-ask"] = flow
    cfg = make_cfg(FakeTransport())
    cfg.approval_originator_only = True
    bot: FakeBot = cfg.bot  # type: ignore[assignment]
    monkeypatch.setattr(
        dispatch_mod, "get_command", lambda *a, **kw: AskQuestionCommand()
    )
    try:
        await _dispatch_control(cfg, "aq:opt:0", "cb-aq")
        assert [c["text"] for c in bot.callback_calls] == [NOT_ORIGINATOR_TEXT]
        assert flow.current_index == 0
        assert flow.answers == {}
        assert claude_mod._ASK_QUESTION_FLOWS["req-ask"] is flow
    finally:
        claude_mod._ASK_QUESTION_FLOWS.pop("req-ask", None)


# ---------------------------------------------------------------------------
# #1133 — opt-in approver list
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("approvers", "originator", "approved"),
    [
        ((2,), None, False),  # no originator (cron/webhook/at/loop)
        ((2,), 1, False),  # even the run's own originator
        ((1, 2), None, True),
        ((), None, True),  # empty list: any allowed user, as before
    ],
    ids=["no-originator-refused", "originator-refused", "approver", "no-list"],
)
async def test_1133_approver_list_gates_approval_taps(
    monkeypatch, control_registries, approvers, originator, approved
) -> None:
    from structlog.testing import capture_logs

    from untether.telegram.approval_originator import NOT_APPROVER_TEXT

    claude_mod = control_registries
    cfg, transport, stdin = _originator_setup(
        monkeypatch, claude_mod, enabled=False, originator=originator
    )
    cfg.approver_user_ids = approvers
    bot: FakeBot = cfg.bot  # type: ignore[assignment]

    with capture_logs() as logs:
        await _dispatch_control(cfg, "claude_control:approve:req-orig", "cb-ap")

    if approved:
        assert [c["text"] for c in bot.callback_calls] == ["Approved"]
        assert stdin.send.await_count == 1
    else:
        assert [c["text"] for c in bot.callback_calls] == [NOT_APPROVER_TEXT]
        assert stdin.send.await_count == 0
        assert "req-orig" in claude_mod._REQUEST_TO_SESSION  # still pending
        assert claude_mod._INFLIGHT_CONTROL_RESPONSES == {}
        assert transport.send_calls == []
        warn = [r for r in logs if r.get("event") == "callback.not_approver"]
        assert len(warn) == 1 and warn[0]["sender_id"] == 1


@pytest.mark.anyio
async def test_1133_approver_list_leaves_other_buttons_alone(monkeypatch) -> None:
    """Only approval-style buttons are gated; e.g. a `/browse` tap isn't."""
    transport = FakeTransport()
    cfg = make_cfg(transport)
    cfg.approver_user_ids = (2,)
    backend = _StubBackend(CommandResult(text="ok"))
    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: backend)

    await _dispatch_control(cfg, "browse:d:x", "cb-br")

    assert backend._handle_called == 1


@pytest.mark.anyio
async def test_1373_unsaved_setting_logs_a_warning_not_a_traceback(
    monkeypatch,
) -> None:
    """#1373: a settings change refused while the prefs file can't be read is
    reported to the user and logged at warning, with no traceback (the issue
    watcher files every error-level ``command.failed``)."""
    from structlog.testing import capture_logs

    from untether.telegram.chat_prefs import ChatPrefsNotSaved
    from untether.telegram.commands.dispatch import _dispatch_command
    from untether.telegram.types import TelegramIncomingMessage

    class _Refusing(_CapturingBackend):
        async def handle(self, ctx: CommandContext) -> CommandResult | None:
            raise ChatPrefsNotSaved

    cfg = make_cfg(FakeTransport())
    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: _Refusing())
    msg = TelegramIncomingMessage(
        transport="telegram",
        chat_id=123,
        message_id=7,
        text="/test_cmd",
        reply_to_message_id=None,
        reply_to_text=None,
        sender_id=1,
    )
    with capture_logs() as logs:
        await _dispatch_command(
            cfg,
            msg,
            "/test_cmd",
            "test_cmd",
            "",
            {},
            AsyncMock(),
            None,
            False,
            None,
            None,
        )
    failed = [e for e in logs if e["event"] == "command.failed"]
    assert len(failed) == 1
    assert failed[0]["log_level"] == "warning"
    assert "exc_info" not in failed[0]
    sent = cfg.exec_cfg.transport.send_calls
    assert any("couldn't save this setting" in m["message"].text for m in sent)


# ---------------------------------------------------------------------------
# #1738 — two quick taps in one place: Approve, then the cancel button that
# took its place when the keyboard shrank
# ---------------------------------------------------------------------------


class _Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    from untether.telegram.commands import cancel as cancel_mod

    clock = _Clock()
    monkeypatch.setattr(cancel_mod.time, "monotonic", clock)
    return clock


async def _tap_cancel(
    cfg, *, message_id: int = 42, arrived: float | None = None
) -> bool:
    """Tap the cancel button on a running card; True if the run was cancelled."""
    from dataclasses import replace

    from untether.runner_bridge import RunningTask
    from untether.telegram.commands.cancel import handle_callback_cancel
    from untether.transport import MessageRef

    task = RunningTask()
    query = replace(_make_callback_query("untether:cancel"), message_id=message_id)
    if arrived is not None:
        query = replace(query, received_at=arrived)
    await handle_callback_cancel(
        cfg, query, {MessageRef(channel_id=123, message_id=message_id): task}
    )
    return task.cancel_requested.is_set()


@pytest.mark.anyio
async def test_1738_double_tap_on_approve_does_not_cancel(
    monkeypatch, control_registries, clock
) -> None:
    from untether.telegram.commands.cancel import JUST_TAPPED_TOAST
    from untether.telegram.tap_guard import TAP_GUARD_S

    cfg, _transport, stdin = _originator_setup(
        monkeypatch, control_registries, enabled=False, originator=None
    )
    bot: FakeBot = cfg.bot  # type: ignore[assignment]

    await _dispatch_control(cfg, "claude_control:approve:req-orig", "cb-1")
    assert stdin.send.await_count == 1
    clock.now += 0.5
    assert not await _tap_cancel(cfg)
    assert bot.callback_calls[-1]["text"] == JUST_TAPPED_TOAST

    # The ignored tap doesn't extend the wait: a deliberate one works.
    clock.now += TAP_GUARD_S - 0.5
    assert await _tap_cancel(cfg)
    assert bot.callback_calls[-1]["text"] == "cancelling..."


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("data", "guarded"),
    [
        ("claude_control:approve:r", True),  # Claude approval / plan card
        ("claude_control:deny:r", True),
        ("claude_control:discuss:r", True),
        ("claude_control:chat:da:s", True),
        ("ia:approve:r", True),  # Codex app-server, Antigravity Ask me
        ("ia:session:r", True),
        ("ia:always:r", True),
        ("aq:opt:0:r", True),  # a question, every engine
        ("agy_plan:approve:r", True),  # Antigravity / Codex plan card
        ("agy_plan:a0:r", True),
        ("browse:d:x", False),
    ],
)
async def test_1738_every_answer_button_guards_its_own_card(
    monkeypatch, clock, data, guarded
) -> None:
    """While the first tap is still being delivered, too: the card is noted
    before the answer goes out."""
    cfg = make_cfg(FakeTransport())
    cancelled: list[bool] = []

    class _Backend:
        async def handle(self, ctx: CommandContext) -> CommandResult | None:
            cancelled.append(await _tap_cancel(cfg))
            cancelled.append(await _tap_cancel(cfg, message_id=43))
            return None

    monkeypatch.setattr(dispatch_mod, "get_command", lambda *a, **kw: _Backend())
    await _dispatch_control(cfg, data, "cb-1")

    assert cancelled == [not guarded, True]  # another card is never held


@pytest.mark.anyio
async def test_1738_tap_under_a_plan_outline_guards_its_progress_card(
    monkeypatch, control_registries, clock
) -> None:
    """The outline is a reply to the run's progress card and is deleted once
    answered, so the card moves up under the finger."""
    from untether.telegram.api_schemas import decode_update
    from untether.telegram.parsing import parse_incoming_update

    cfg, _transport, stdin = _originator_setup(
        monkeypatch, control_registries, enabled=False, originator=None
    )
    tap = parse_incoming_update(
        decode_update(
            json.dumps(
                {
                    "update_id": 1,
                    "callback_query": {
                        "id": "cb-1",
                        "from": {"id": 1},
                        "data": "claude_control:approve:req-orig",
                        "message": {
                            "message_id": 44,
                            "chat": {"id": 123, "type": "private"},
                            "reply_to_message": {"message_id": 42},
                        },
                    },
                }
            )
        ),
        chat_id=123,
        polled_at=clock(),
    )
    assert isinstance(tap, TelegramCallbackQuery)
    command_id, args_text = _parse_callback_data(tap.data or "")
    await _dispatch_callback(
        cfg,
        tap,
        command_id,
        args_text,
        None,
        {},
        AsyncMock(),
        None,
        False,
        None,
        tap.callback_query_id,
    )

    assert stdin.send.await_count == 1
    assert not await _tap_cancel(cfg, message_id=42)
    assert await _tap_cancel(cfg, message_id=43)  # another run's card


def _button(data: str) -> dict[str, str]:
    return {"text": "x", "callback_data": data}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("command", "request_id"),
    [("claude_control", "da:gone"), ("claude_control", "r-gone"), ("ia", "r-gone")],
)
@pytest.mark.parametrize(
    ("shows", "taken_off"),
    [
        ("its own and cancel", True),
        ("none any more", False),
        ("another request too", False),
    ],
)
async def test_1935_an_expired_card_loses_its_buttons_not_its_text(
    control_registries, command: str, request_id: str, shows: str, taken_off: bool
) -> None:
    """After a restart: the toast says "expired", and the plan stays readable.
    A message that has become the run's answer, or a live card, is left alone."""
    from untether.telegram.api_schemas import decode_update
    from untether.telegram.parsing import parse_incoming_update

    data = f"{command}:approve:{request_id}"
    rows = [
        [_button(data), _button(f"{command}:deny:{request_id}")],
        [_button("untether:cancel")],
    ]
    if shows == "none any more":
        rows = []
    elif shows == "another request too":
        rows.append([_button(f"{command}:approve:r-other")])
    entities = [{"type": "bold", "offset": 0, "length": 4}]
    card = {
        "message_id": 44,
        "chat": {"id": 123, "type": "private"},
        "text": "Plan: do it",
        "entities": entities,
        "reply_markup": {"inline_keyboard": rows},
    }
    query = {"id": "cb-1", "from": {"id": 1}, "data": data, "message": card}
    update = decode_update(json.dumps({"update_id": 1, "callback_query": query}))
    tap = parse_incoming_update(update, chat_id=123)
    assert isinstance(tap, TelegramCallbackQuery)
    transport = FakeTransport()
    args = (*_parse_callback_data(data), None, {}, AsyncMock(), None, False, None)
    cfg = make_cfg(transport)
    await _dispatch_callback(cfg, tap, *args, tap.callback_query_id)

    assert [c["text"] for c in cfg.bot.callback_calls] == ["This request has expired"]
    edits = [c for c in transport.edit_calls if c["ref"].message_id == 44]
    assert len(edits) == taken_off
    if taken_off:
        message = edits[0]["message"]
        assert message.text == "Plan: do it"
        assert message.extra["entities"] == entities
        assert message.extra["reply_markup"] == {"inline_keyboard": []}


@pytest.mark.anyio
async def test_1935_a_message_edited_since_the_tap_keeps_its_new_text(
    control_registries, monkeypatch
) -> None:
    """It became the run's answer while the tap was being answered."""
    from untether.telegram import tap_guard

    data = "claude_control:approve:r-gone"
    markup = {"inline_keyboard": [[_button(data)]]}
    tap_guard.note_buttons_sent(123, 44, markup)
    transport = FakeTransport()
    cfg = make_cfg(transport)
    answer = cfg.bot.answer_callback_query

    async def answered(*args, **kwargs):
        tap_guard.note_buttons_sent(123, 44, None, text="The answer")
        return await answer(*args, **kwargs)

    monkeypatch.setattr(cfg.bot, "answer_callback_query", answered)
    tap = TelegramCallbackQuery(
        transport="telegram",
        chat_id=123,
        message_id=44,
        callback_query_id="cb-1",
        data=data,
        sender_id=1,
        raw={"message": {"text": "Plan: do it", "reply_markup": markup}},
    )
    args = (*_parse_callback_data(data), None, {}, AsyncMock(), None, False, None)
    await _dispatch_callback(cfg, tap, *args, tap.callback_query_id)
    assert not [c for c in transport.edit_calls if c["ref"].message_id == 44]


@pytest.mark.anyio
async def test_1738_refused_tap_does_not_hold_up_cancel(
    monkeypatch, control_registries, clock
) -> None:
    """Someone else's refused approval tap answered nothing."""
    cfg, _transport, _stdin = _originator_setup(
        monkeypatch, control_registries, enabled=True, originator=2
    )
    await _dispatch_control(cfg, "claude_control:approve:req-orig", "cb-1")
    assert await _tap_cancel(cfg)


@pytest.mark.anyio
@pytest.mark.parametrize("reply_to", [None, 42], ids=["bare", "reply"])
async def test_1738_typed_cancel_is_never_held(
    monkeypatch, control_registries, clock, reply_to
) -> None:
    from untether.runner_bridge import RunningTask
    from untether.telegram.commands.cancel import handle_cancel
    from untether.telegram.types import TelegramIncomingMessage
    from untether.transport import MessageRef

    cfg, _transport, _stdin = _originator_setup(
        monkeypatch, control_registries, enabled=False, originator=None
    )
    await _dispatch_control(cfg, "claude_control:approve:req-orig", "cb-1")
    await _SlowTelegram(clock, delay=3.0).edit(_CANCEL_ONLY)
    # The ignored button tap doesn't use up /cancel's own dedup claim either.
    assert not await _tap_cancel(cfg)

    task = RunningTask()
    msg = TelegramIncomingMessage(
        transport="telegram",
        chat_id=123,
        message_id=50,
        text="/cancel",
        reply_to_message_id=reply_to,
        reply_to_text=None,
        sender_id=1,
    )
    await handle_cancel(cfg, msg, {MessageRef(channel_id=123, message_id=42): task})
    assert task.cancel_requested.is_set()


def test_1738_tapped_cards_are_forgotten(clock) -> None:
    from untether.telegram import tap_guard

    for message_id in range(500):
        tap_guard.note_card_tapped(123, message_id, "ia:deny:r")
    clock.now += tap_guard._FORGET_S
    tap_guard.note_card_tapped(123, 1, "ia:deny:r")
    assert list(tap_guard._RECENT_TAPS) == [(123, 1)]


# The edit that takes the answered buttons away is paced in a group, so it
# lands seconds after the tap: the hold starts again when it does.

_APPROVE = "claude_control:approve:req-orig"
_CANCEL_ROW = [{"text": "cancel", "callback_data": "untether:cancel"}]
_CANCEL_ONLY = {"inline_keyboard": [_CANCEL_ROW]}


class _SlowTelegram:
    """The real outbox client over a bot whose edits and deletes land
    ``delay`` seconds after they are queued."""

    def __init__(self, clock: _Clock, *, delay: float, ok: bool = True) -> None:
        from tests.test_telegram_queue import FakeBot as QueueBot
        from untether.telegram.client import TelegramClient

        class _Bot(QueueBot):
            async def edit_message_text(self, *args, **kwargs):
                clock.now += delay
                result = await super().edit_message_text(*args, **kwargs)
                return result if ok else None

            async def delete_message(self, *args, **kwargs):
                clock.now += delay
                return ok and await super().delete_message(*args, **kwargs)

        self.client = TelegramClient(
            client=_Bot(), private_chat_rps=0.0, group_chat_rps=0.0
        )

    async def edit(self, markup, message_id: int = 42) -> None:
        await self.client.edit_message_text(
            123, message_id, "card", reply_markup=markup
        )


async def _approve(monkeypatch, control_registries):
    cfg, _transport, stdin = _originator_setup(
        monkeypatch, control_registries, enabled=False, originator=None
    )
    await _dispatch_control(cfg, _APPROVE, "cb-1")
    assert stdin.send.await_count == 1
    return cfg


@pytest.mark.anyio
async def test_1738_hold_starts_again_when_the_buttons_go(
    monkeypatch, control_registries, clock
) -> None:
    cfg = await _approve(monkeypatch, control_registries)
    telegram = _SlowTelegram(clock, delay=3.0)
    await telegram.edit(_CANCEL_ONLY)

    clock.now += 0.3
    assert not await _tap_cancel(cfg)
    # A later progress edit doesn't renew it.
    await _SlowTelegram(clock, delay=0.2).edit(_CANCEL_ONLY)
    clock.now += 2.0  # 2.5 s after the buttons went
    assert await _tap_cancel(cfg)


@pytest.mark.anyio
async def test_1738_cancel_works_while_the_old_buttons_still_show(
    monkeypatch, control_registries, clock
) -> None:
    cfg = await _approve(monkeypatch, control_registries)
    # A repaint that still has the tapped button isn't the one that counts.
    still = {
        "inline_keyboard": [[{"text": "A", "callback_data": _APPROVE}], _CANCEL_ROW]
    }
    await _SlowTelegram(clock, delay=2.5).edit(still)
    assert await _tap_cancel(cfg)


@pytest.mark.anyio
async def test_1738_failed_edit_leaves_no_hold(
    monkeypatch, control_registries, clock
) -> None:
    from untether.telegram import tap_guard

    cfg = await _approve(monkeypatch, control_registries)
    await _SlowTelegram(clock, delay=3.0, ok=False).edit(_CANCEL_ONLY)
    assert await _tap_cancel(cfg)
    # Nor does an edit that only gets through much later.
    clock.now += tap_guard._FORGET_S
    tap_guard.note_buttons_sent(123, 42, _CANCEL_ONLY)
    assert await _tap_cancel(cfg)


@pytest.mark.anyio
async def test_1738_late_tap_does_not_wait_for_the_next_edit(
    monkeypatch, control_registries, clock
) -> None:
    """A tap on buttons that had already gone (a slow phone)."""
    cfg = await _approve(monkeypatch, control_registries)
    await _SlowTelegram(clock, delay=1.0).edit(_CANCEL_ONLY)
    await _dispatch_control(cfg, _APPROVE, "cb-2")
    clock.now += 10
    await _SlowTelegram(clock, delay=0.1).edit(_CANCEL_ONLY)
    assert await _tap_cancel(cfg)


@pytest.mark.anyio
async def test_1738_outline_going_away_holds_its_progress_card(clock) -> None:
    from untether.telegram import tap_guard

    cfg = make_cfg(FakeTransport())
    tap_guard.note_card_tapped(123, 44, _APPROVE, card_id=42)
    await _SlowTelegram(clock, delay=3.0).client.delete_message(123, 44)
    clock.now += 0.3
    assert not await _tap_cancel(cfg, message_id=42)
    assert await _tap_cancel(cfg, message_id=43)
    clock.now += 2.2
    assert await _tap_cancel(cfg, message_id=42)


# ---------------------------------------------------------------------------
# #1833 / #1817 — a second tap that lands on the next request's buttons
# ---------------------------------------------------------------------------


def _next_request(monkeypatch, prefix: str) -> tuple[Any, list[tuple[str, str]]]:
    """Two requests waiting on one card, answered through the real commands:
    Claude's (``claude_control:``) or a responder engine's (``ia:``, Codex and
    Antigravity). Returns the config and the (request, action) answers sent."""
    from untether.interactive.registry import register
    from untether.telegram.commands.claude_control import BACKEND, IA_BACKEND

    answered: list[tuple[str, str]] = []

    class _Engine:
        engine = "codex"
        callback_prefix = prefix

        def is_alive(self, session_key: str) -> bool:
            return True

        async def respond(self, request_id, session_key, decision) -> bool:
            answered.append((request_id, decision.action))
            return True

    for rid in ("r1", "r2"):
        register(rid, session_key="codex:s", responder=_Engine(), tool_name="Bash")
    monkeypatch.setattr(
        dispatch_mod,
        "get_command",
        lambda name, **kw: BACKEND if name == "claude_control" else IA_BACKEND,
    )
    return make_cfg(FakeTransport()), answered


def _keyboard(*data: str) -> dict:
    return {
        "inline_keyboard": [[{"text": d, "callback_data": d}] for d in data]
        + [_CANCEL_ROW]
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("prefix", "first", "second"),
    [
        ("claude_control", "approve", "approve"),
        ("claude_control", "deny", "approve"),
        ("claude_control", "approve", "deny"),
        ("ia", "approve", "approve"),
        ("ia", "deny", "deny"),
        ("ia", "session", "session"),
        ("ia", "always", "always"),
    ],
)
@pytest.mark.parametrize("delay", [0.2, 5.0], ids=["private", "busy-group"])
async def test_1833_a_second_tap_never_answers_the_next_request(
    monkeypatch, control_registries, clock, prefix, first, second, delay
) -> None:
    from untether.telegram.tap_guard import NEW_REQUEST_TOAST, TAP_GUARD_S

    cfg, answered = _next_request(monkeypatch, prefix)
    bot: FakeBot = cfg.bot  # type: ignore[assignment]
    await _dispatch_control(cfg, f"{prefix}:{first}:r1", "cb-1")
    # Before the card changes, a repeat tap reads "Already answered".
    await _dispatch_control(cfg, f"{prefix}:{first}:r1", "cb-1b")
    assert bot.callback_calls[-1]["text"].startswith("Already answered")
    await _SlowTelegram(clock, delay=delay).edit(_keyboard(f"{prefix}:{second}:r2"))

    clock.now += 0.6
    for _ in range(2):
        await _dispatch_control(cfg, f"{prefix}:{second}:r2", "cb-2")
        assert bot.callback_calls[-1]["text"] == NEW_REQUEST_TOAST
    assert answered == [("r1", first)]
    assert "r2" in control_registries._REQUEST_TO_SESSION

    # The refused taps don't make the wait any longer, and a real tap works.
    clock.now += TAP_GUARD_S - 0.5
    await _dispatch_control(cfg, f"{prefix}:{second}:r2", "cb-3")
    assert answered == [("r1", first), ("r2", second)]


@pytest.mark.anyio
async def test_1833_the_new_buttons_can_beat_the_reply_to_our_edit(
    monkeypatch, control_registries, clock
) -> None:
    """A slow answer from Telegram: the phone already shows the next request,
    long after the first tap. Held once, not for ever."""
    cfg, answered = _next_request(monkeypatch, "ia")
    await _dispatch_control(cfg, "ia:approve:r1", "cb-1")
    clock.now += 6.0
    await _dispatch_control(cfg, "ia:approve:r2", "cb-2")
    assert answered == [("r1", "approve")]
    clock.now += 2.1
    await _dispatch_control(cfg, "ia:approve:r2", "cb-3")
    assert answered == [("r1", "approve"), ("r2", "approve")]


@pytest.mark.anyio
async def test_1833_other_messages_are_held_only_when_one_goes_away(
    monkeypatch, control_registries, clock
) -> None:
    """Two standalone approval messages: answering one deletes it, so the
    other can move up under the finger."""
    from untether.telegram.tap_guard import new_request_tapped, note_card_tapped

    note_card_tapped(123, 44, "ia:approve:r1")
    assert not new_request_tapped(123, 45, "ia:approve:r2")
    await _SlowTelegram(clock, delay=3.0).client.delete_message(123, 44)
    clock.now += 0.3
    assert new_request_tapped(123, 45, "ia:approve:r2")
    assert not new_request_tapped(124, 45, "ia:approve:r2")  # another chat
    clock.now += 2.0
    assert not new_request_tapped(123, 45, "ia:approve:r2")


@pytest.mark.anyio
async def test_1817_a_second_tap_never_answers_the_next_question(
    monkeypatch, control_registries, clock
) -> None:
    """The edit has landed, so the second tap carries question 2's number."""
    from untether.interactive.questions import _ASK_QUESTION_FLOWS, AskQuestionState
    from untether.telegram.commands.ask_question import AskQuestionCommand
    from untether.telegram.tap_guard import NEW_REQUEST_TOAST

    flow = AskQuestionState(
        request_id="req-q",
        channel_id=123,
        questions=[
            {"question": q, "options": [{"label": "a"}, {"label": "b"}]}
            for q in ("Tree?", "Metal?", "Cloth?")
        ],
    )
    _ASK_QUESTION_FLOWS["req-q"] = flow
    cfg = make_cfg(FakeTransport())
    bot: FakeBot = cfg.bot  # type: ignore[assignment]
    monkeypatch.setattr(
        dispatch_mod, "get_command", lambda *a, **kw: AskQuestionCommand()
    )
    try:
        await _dispatch_control(cfg, "aq:opt:1:q0:req-q", "cb-1")
        # Still question 1's button on this phone.
        await _dispatch_control(cfg, "aq:opt:1:q0:req-q", "cb-2")
        assert bot.callback_calls[-1]["text"] == "Already answered"
        await _SlowTelegram(clock, delay=3.0).edit(_keyboard("aq:opt:1:q1:req-q"))
        clock.now += 0.5
        await _dispatch_control(cfg, "aq:opt:1:q1:req-q", "cb-3")
        assert bot.callback_calls[-1]["text"] == NEW_REQUEST_TOAST
        assert flow.answers == {"Tree?": "b"}
        clock.now += 2.0
        await _dispatch_control(cfg, "aq:opt:1:q1:req-q", "cb-4")
        assert flow.answers == {"Tree?": "b", "Metal?": "b"}
    finally:
        _ASK_QUESTION_FLOWS.pop("req-q", None)


@pytest.mark.anyio
@pytest.mark.parametrize("prefix", ["claude_control", "ia"])
async def test_1833_a_request_withdrawn_under_the_finger(
    monkeypatch, control_registries, clock, prefix
) -> None:
    """The engine withdraws r1 just before the first tap: it lands on r2, or
    on cancel. Neither was meant."""
    from untether.interactive import registry
    from untether.telegram.tap_guard import NEW_REQUEST_TOAST, TAP_GUARD_S

    cfg, answered = _next_request(monkeypatch, prefix)
    bot: FakeBot = cfg.bot  # type: ignore[assignment]
    telegram = _SlowTelegram(clock, delay=0.0)
    await telegram.edit(_keyboard(f"{prefix}:approve:r1"))
    clock.now += 30
    registry.withdraw("r1", channel_id=123)
    await telegram.edit(_CANCEL_ONLY)
    await telegram.edit(_keyboard(f"{prefix}:approve:r2"))
    clock.now += 0.1
    await _dispatch_control(cfg, f"{prefix}:approve:r2", "cb-1")
    assert bot.callback_calls[-1]["text"] == NEW_REQUEST_TOAST
    assert answered == []
    assert not await _tap_cancel(cfg)
    assert "r2" in control_registries._REQUEST_TO_SESSION

    clock.now += TAP_GUARD_S
    await _dispatch_control(cfg, f"{prefix}:approve:r2", "cb-2")
    assert answered == [("r2", "approve")]


@pytest.mark.anyio
async def test_1833_buttons_that_just_appeared_can_be_tapped(
    monkeypatch, control_registries, clock
) -> None:
    """Nothing was there before, so a first request is never held."""
    cfg, answered = _next_request(monkeypatch, "ia")
    telegram = _SlowTelegram(clock, delay=0.0)
    await telegram.edit(_CANCEL_ONLY)
    await telegram.edit(_keyboard("ia:approve:r1"))
    await _dispatch_control(cfg, "ia:approve:r1", "cb-1")
    assert answered == [("r1", "approve")]


@pytest.mark.anyio
@pytest.mark.parametrize("tapped", [True, False], ids=["tapped", "withdrawn"])
async def test_1833_a_delete_after_the_buttons_went_holds_the_chat(
    clock, tapped
) -> None:
    """The card loses its buttons first and goes later: another one moves up."""
    from untether.telegram import tap_guard

    telegram = _SlowTelegram(clock, delay=0.0)
    await telegram.edit(_keyboard("ia:approve:r1"), 44)
    if tapped:
        tap_guard.note_card_tapped(123, 44, "ia:approve:r1")
    await telegram.edit(_CANCEL_ONLY, 44)
    clock.now += 100  # not only for as long as a tap is remembered
    if tapped:
        tap_guard.note_card_tapped(123, 44, "ia:approve:r1")
        clock.now += 5
    assert not tap_guard.new_request_tapped(123, 45, "ia:approve:r2")

    await telegram.client.delete_message(123, 44)
    clock.now += 0.3
    assert tap_guard.new_request_tapped(123, 45, "ia:approve:r2")
    assert not tap_guard.new_request_tapped(124, 45, "ia:approve:r2")
    clock.now += tap_guard.TAP_GUARD_S
    assert not tap_guard.new_request_tapped(123, 45, "ia:approve:r2")


@pytest.mark.anyio
async def test_1833_edits_without_buttons_never_renew_the_hold(clock) -> None:
    from untether.telegram import tap_guard

    telegram = _SlowTelegram(clock, delay=0.0)
    await telegram.edit(_keyboard("ia:approve:r1"))
    tap_guard.note_card_tapped(123, 42, "ia:approve:r1")
    await telegram.edit(_CANCEL_ONLY)
    for _ in range(3):
        clock.now += 0.8
        await telegram.edit(_CANCEL_ONLY)
    assert not tap_guard.new_request_tapped(123, 42, "ia:approve:r2")
    assert not tap_guard.just_tapped(123, 42)


def test_1833_remembered_cards_are_bounded_oldest_spent_first(clock) -> None:
    from untether.telegram import tap_guard

    tap_guard.note_buttons_sent(123, 1, _keyboard("ia:approve:live"))
    for message_id in range(2, tap_guard._CARDS_MAX + 50):
        data = f"ia:approve:r{message_id}"
        tap_guard.note_buttons_sent(123, message_id, _keyboard(data))
        tap_guard.note_buttons_sent(123, message_id, _CANCEL_ONLY)
    assert len(tap_guard._CARDS) == tap_guard._CARDS_MAX
    assert (123, 1) in tap_guard._CARDS and (123, 2) not in tap_guard._CARDS


@pytest.mark.anyio
async def test_1833_an_outline_deleted_later_still_holds_its_progress_card(
    clock,
) -> None:
    """Its buttons went first; the card moves up only with the delete."""
    from untether.telegram import tap_guard

    cfg = make_cfg(FakeTransport())
    telegram = _SlowTelegram(clock, delay=0.0)
    tap_guard.note_card_tapped(123, 44, _APPROVE, card_id=42)
    await telegram.edit(_CANCEL_ONLY, 44)
    clock.now += 10
    await telegram.client.delete_message(123, 44)
    clock.now += 0.3
    assert not await _tap_cancel(cfg, message_id=42)
    assert await _tap_cancel(cfg, message_id=43)
    clock.now += tap_guard.TAP_GUARD_S
    assert await _tap_cancel(cfg, message_id=42)


# ---------------------------------------------------------------------------
# #1818 — a tap counts from when it arrived, not from when it was handled
# ---------------------------------------------------------------------------


async def _tap_at(cfg, data: str, arrived: float, *, message_id: int = 42) -> None:
    from dataclasses import replace

    query = replace(
        _make_callback_query(data), message_id=message_id, received_at=arrived
    )
    command_id, args_text = _parse_callback_data(data)
    await _dispatch_callback(
        cfg,
        query,
        command_id,
        args_text,
        None,
        {},
        AsyncMock(),
        None,
        False,
        None,
        f"cb-{arrived}",
    )


@pytest.mark.anyio
@pytest.mark.parametrize("prefix", ["claude_control", "ia"])
@pytest.mark.parametrize("late_by", [0.0, 4.0, 30.0], ids=["now", "4s", "30s"])
@pytest.mark.parametrize("how", ["tapped", "withdrawn"])
async def test_1818_a_tap_handled_late_is_still_held(
    monkeypatch, control_registries, clock, prefix, late_by, how
) -> None:
    """The loop was busy: the tap came 0.6 s after r2 took r1's place."""
    from untether.telegram.tap_guard import NEW_REQUEST_TOAST

    cfg, answered = _next_request(monkeypatch, prefix)
    bot: FakeBot = cfg.bot  # type: ignore[assignment]
    telegram = _SlowTelegram(clock, delay=0.0)
    await telegram.edit(_keyboard(f"{prefix}:approve:r1"))
    if how == "tapped":
        await _tap_at(cfg, f"{prefix}:approve:r1", clock.now)
        answered.clear()
    await telegram.edit(_keyboard(f"{prefix}:approve:r2"))
    changed = clock.now
    clock.now += 0.6 + late_by
    # The answer to our edit can also come later than the tap itself.
    for arrived in (changed - 5, changed + 0.6, changed + 1.9):
        await _tap_at(cfg, f"{prefix}:approve:r2", arrived)
        assert bot.callback_calls[-1]["text"] == NEW_REQUEST_TOAST
        assert not await _tap_cancel(cfg, arrived=changed + 0.6)
    assert answered == []
    clock.now += 2.0
    await _tap_at(cfg, f"{prefix}:approve:r2", changed + 2.1)
    assert answered == [("r2", "approve")]


@pytest.mark.anyio
async def test_1818_a_tap_from_before_another_message_went_is_meant(
    monkeypatch, control_registries, clock
) -> None:
    """Handled after a card above it was deleted, but tapped 4 s before that."""
    cfg, answered = _next_request(monkeypatch, "ia")
    telegram = _SlowTelegram(clock, delay=0.0)
    await telegram.edit(_keyboard("ia:approve:r1"), 44)
    await telegram.edit(_keyboard("ia:approve:r2"), 45)
    clock.now += 60
    await telegram.client.delete_message(123, 44)
    gone = clock.now
    clock.now += 5
    await _tap_at(cfg, "ia:approve:r2", gone + 0.5, message_id=45)
    assert answered == []
    await _tap_at(cfg, "ia:approve:r2", gone - 4, message_id=45)
    assert answered == [("r2", "approve")]


@pytest.mark.anyio
async def test_1818_the_hold_starts_when_the_first_tap_arrived(
    monkeypatch, control_registries, clock
) -> None:
    """Both taps waited 5 s in the queue, but came 3 s apart."""
    cfg, answered = _next_request(monkeypatch, "ia")
    clock.now += 5
    await _tap_at(cfg, "ia:approve:r1", clock.now - 5)
    assert answered == [("r1", "approve")]
    assert await _tap_cancel(cfg, arrived=clock.now - 2)


@pytest.mark.anyio
async def test_1818_a_cancel_from_before_the_card_changed_is_meant(
    monkeypatch, control_registries, clock
) -> None:
    cfg = await _approve(monkeypatch, control_registries)
    clock.now += 10
    await _SlowTelegram(clock, delay=0.0).edit(_CANCEL_ONLY)
    changed = clock.now
    clock.now += 6
    assert not await _tap_cancel(cfg, arrived=changed + 1)
    assert await _tap_cancel(cfg, arrived=changed - 4)


@pytest.mark.anyio
async def test_1817_type_your_answer_is_about_its_question(
    monkeypatch, control_registries
) -> None:
    """A reply to that message is for the question whose Other was tapped."""
    from untether.interactive.questions import _ASK_QUESTION_FLOWS, AskQuestionState
    from untether.telegram.commands.ask_question import AskQuestionCommand
    from untether.telegram.tap_guard import message_about

    transport = FakeTransport()
    cfg = make_cfg(transport)
    monkeypatch.setattr(
        dispatch_mod, "get_command", lambda *a, **kw: AskQuestionCommand()
    )
    questions = [{"question": q, "options": [{"label": "a"}]} for q in ("A?", "B?")]
    for card, rid in enumerate(("req-1", "req-2"), start=50):
        flow = AskQuestionState(rid, 123, questions, current_index=1)
        monkeypatch.setitem(_ASK_QUESTION_FLOWS, rid, flow)
        await _tap_at(cfg, f"aq:other:q1:{rid}", card, message_id=card)
        sent = transport.send_calls[-1]
        assert "Type your answer" in sent["message"].text
        about = message_about(123, sent["ref"].message_id)
        assert about is not None and about.notice
        assert (about.request_id, about.question) == (rid, 1)


@pytest.mark.anyio
async def test_1818_a_button_answer_is_noted_from_its_arrival(
    monkeypatch, control_registries, clock
) -> None:
    from untether.interactive import questions
    from untether.telegram.commands.ask_question import AskQuestionCommand

    monkeypatch.setattr(
        dispatch_mod, "get_command", lambda *a, **kw: AskQuestionCommand()
    )
    asked = [{"question": "A?", "options": [{"label": "a"}]}]
    flow = questions.AskQuestionState("req-1", 123, asked)
    monkeypatch.setitem(questions._ASK_QUESTION_FLOWS, "req-1", flow)
    await _tap_at(make_cfg(FakeTransport()), "aq:opt:0:q0:req-1", clock.now - 4)
    assert [(at, rid) for at, *_, rid in questions._ANSWERS] == [
        (clock.now - 4, "req-1")
    ]


@pytest.mark.anyio
async def test_1817_an_old_other_button_records_the_question_it_opened(
    monkeypatch, control_registries
) -> None:
    """Drawn before an upgrade: ``aq:other``, without a request."""
    from untether.interactive.questions import _ASK_QUESTION_FLOWS, AskQuestionState
    from untether.telegram.commands.ask_question import AskQuestionCommand
    from untether.telegram.tap_guard import message_about

    transport = FakeTransport()
    monkeypatch.setattr(
        dispatch_mod, "get_command", lambda *a, **kw: AskQuestionCommand()
    )
    flow = AskQuestionState("req-1", 123, [{"question": "A?"}])
    monkeypatch.setitem(_ASK_QUESTION_FLOWS, "req-1", flow)
    await _dispatch_control(make_cfg(transport), "aq:other", "cb-1")
    about = message_about(123, transport.send_calls[-1]["ref"].message_id)
    assert about is not None and (about.request_id, about.question) == ("req-1", 0)


@pytest.mark.anyio
@pytest.mark.parametrize("how", ["send", "edit"])
async def test_1818_the_client_passes_on_the_text_telegram_took(
    monkeypatch, clock, how
) -> None:
    """A question drawn behind an approval counts from that send or edit."""
    from untether.interactive import questions, registry
    from untether.telegram.tap_guard import first_shown

    flow = questions.AskQuestionState("req-q", 123, [{"question": "A?"}])
    monkeypatch.setitem(questions._ASK_QUESTION_FLOWS, "req-q", flow)
    for rid in ("req-q", "req-a"):
        monkeypatch.setitem(registry._REQUEST_TO_SESSION, rid, "codex:s")
    client = _SlowTelegram(clock, delay=0.0).client
    text, markup = "▸ Run command\n▸ ❓ A? · 5s", _keyboard("ia:approve:req-a")
    if how == "send":
        await client.send_message(123, text, reply_markup=markup)
    else:
        await client.edit_message_text(123, 42, text, reply_markup=markup)
    assert first_shown("req-q", 0) == clock.now


@pytest.mark.anyio
@pytest.mark.parametrize("tapped", [True, False], ids=["tapped", "withdrawn"])
async def test_1935_a_delete_in_another_topic_holds_nothing(clock, tapped) -> None:
    """Only a message of the same topic can move up under the finger."""
    from untether.telegram import tap_guard
    from untether.telegram.api_models import Chat, Message

    def in_topic(message_id: int, markup, **kw) -> None:
        message = Message(
            message_id=message_id,
            chat=Chat(id=123, type="supergroup"),
            message_thread_id=7,
            is_topic_message=True,
        )
        tap_guard.note_buttons_sent(123, message_id, markup, message=message, **kw)

    in_topic(44, _keyboard("ia:approve:r1"))
    if tapped:
        tap_guard.note_card_tapped(123, 44, "ia:approve:r1")
    in_topic(44, _CANCEL_ONLY)
    clock.now += 20
    tap_guard.note_buttons_sent(123, 44, None, deleted=True)
    clock.now += 0.3
    held = partial(tap_guard.new_request_tapped, 123, 45, "ia:approve:r2")
    assert not held(thread_id=8)
    assert not held(thread_id=None)  # General
    assert held(thread_id=7)
